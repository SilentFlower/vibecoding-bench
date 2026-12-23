"""验证正式直发的许可、代理归属和同一步公开事件。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition, Event, Lock
from time import time_ns
from types import MethodType, SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import tui_direct
from tui_direct import DirectModel, DirectRejected, MODEL_PATHS, _policy_response
from tui_messages import ModelResponseError, WireStep
from tui_session import _Actor
from tui_websearch import WebSearch


class DirectModelTests(TestCase):
    """用正式模块测试准入和投影。挂起时观察客户端已可读的分片。"""

    def setUp(self):
        """装配同账号同代预留。@return 无。"""
        future = time_ns() // 1_000_000 + 90_000
        self.events = []
        self.claim = SimpleNamespace(account_token='test-only', expires_at=future, kind='new',
                                     direct_options={},
                                     reservation={'account_id': 12, 'environment_id': 'a' * 32, 'generation': 2,
                                                  'reservation_id': 'fixture-reservation',
                                                  'deadline_unix_ms': future})
        self.step = WireStep([])
        self.step.native = ('turn', 2)
        self.step.native_model = 'claude-sonnet-4-6'
        launcher = SimpleNamespace(direct_proxy=Mock(return_value='socks5h://192.0.2.8:1090'))
        launcher.startup_proxy = Mock(side_effect=lambda reservation: (launcher.direct_proxy(reservation), lambda: True))
        process = SimpleNamespace(pid=123, poll=Mock(return_value=None))
        self.actor = SimpleNamespace(claim=self.claim, step=self.step, oauth_file=True, dead=Event(),
                                     changed=Condition(), driver=SimpleNamespace(lock=Condition(), launcher=launcher),
                                     agent_offer=None, process=process, _main_request=Mock(return_value=True), _advance_tool_receipts=Mock(),
                                     room_lease=Mock(),
                                     _publish=self.publish, _observe=lambda step, frame: step.observe(frame), abort=Mock())
        self.actor._claim_model_step = MethodType(_Actor._claim_model_step, self.actor)
        self.direct = DirectModel(self.actor)
        self.offer = {'url': MODEL_PATHS[0], 'body': '{"stream":true}'}
        self.scope = {'turn': 'turn', 'step': 2}
        self.usage = {'input_tokens': 37, 'output_tokens': 19}

    def test_startup_policy_uses_original_account_before_model_permission(self):
        """Team 启动前可读真实策略，原模型许可继续保持未认领。@return 无。"""
        body = b'{"restrictions":{},"compliance_taints":[],"defaults":{}}'
        http = self.policy_http()
        upstream = Mock(return_value=(200, [(b'content-type', b'application/json'),
            (b'etag', b'original-policy'), (b'transfer-encoding', b'chunked')], body))
        with patch('tui_direct._cli_peer', return_value=True), patch('tui_direct._policy_response', upstream):
            self.direct.policy(http)
        self.assertFalse(self.direct.started.is_set())
        self.assertIsNone(self.direct.ticket)
        self.assertIsNone(self.direct.step)
        self.assertEqual(http.wfile.getvalue(), body)
        http.send_response.assert_called_once_with(200)
        self.assertIn(('etag', 'original-policy'), [args.args for args in http.send_header.call_args_list])
        self.actor.driver.launcher.direct_proxy.assert_called_once_with(self.claim.reservation)
        self.actor.abort.assert_not_called()

    def test_native_startup_permit_does_not_fetch_policy_or_spend_model_permission(self):
        """新启动入口仅返回本机连接许可，真实 HTTPS 由 CLI 执行。@return 无。"""
        http = self.policy_http()
        http.headers['X-Flower-Startup-Permit'] = '1'
        with patch('tui_direct._cli_peer', return_value=True), patch('tui_direct._policy_response') as fetch:
            self.direct.policy(http)
        self.assertEqual(json.loads(http.wfile.getvalue()), {'tunnel_bearer': self.direct.startup_bearer})
        fetch.assert_not_called()
        self.assertFalse(self.step.claimed)
        self.assertIsNone(self.direct.ticket)

    def test_native_startup_tunnel_keeps_model_state_and_rejects_refresh_target(self):
        """原 CLI 的启动连接独立于模型许可，刷新和外来连接保持出口限制。@return 无。"""
        permit = self.policy_http()
        permit.headers['X-Flower-Startup-Permit'] = '1'
        with patch('tui_direct._cli_peer', return_value=True):
            self.direct.policy(permit)
        for target, secret, peer, expected in (
            ('api.anthropic.com:443', self.direct.startup_bearer, True, True),
            ('platform.claude.com:443', self.direct.startup_bearer, True, False),
            ('api.anthropic.com:443', 'foreign', True, False),
            ('api.anthropic.com:443', self.direct.startup_bearer, False, False),
        ):
            http = SimpleNamespace(path=target, headers={'Proxy-Authorization': 'Bearer ' + secret}, send_error=Mock())
            with self.subTest(target=target, peer=peer), patch('tui_direct._cli_peer', return_value=peer), \
                    patch('tui_direct._relay') as relay:
                self.direct.connect(http)
                self.assertEqual(relay.await_count, int(expected))
                if expected:
                    self.assertEqual(relay.await_args.args[1].host, '192.0.2.8')
                else:
                    http.send_error.assert_called_once_with(403)
            self.assertFalse(self.step.claimed)
            self.assertFalse(self.direct.tunnel_open)

    def test_startup_proxy_revision_invalidates_old_tunnel_and_keeps_at_rotation(self):
        """代理配置变化替换连接许可，普通 AT 更新沿同账号连接身份继续逐请求核对。@return 无。"""
        def permit():
            http = self.policy_http()
            http.headers['X-Flower-Startup-Permit'] = '1'
            self.direct.policy(http)
            return json.loads(http.wfile.getvalue())['tunnel_bearer']

        with patch('tui_direct._cli_peer', return_value=True), patch('tui_direct._relay') as relay:
            first = permit()
            self.claim.account_token = 'rotated-account-token'
            self.assertEqual(permit(), first)
            self.actor.driver.launcher.direct_proxy.return_value = 'socks5h://192.0.2.9:1090'
            second = permit()
            self.assertNotEqual(first, second)
            stale = SimpleNamespace(path='api.anthropic.com:443',
                                    headers={'Proxy-Authorization': 'Bearer ' + first}, send_error=Mock())
            self.direct.connect(stale)
            stale.send_error.assert_called_once_with(403)
            fresh = SimpleNamespace(path='api.anthropic.com:443',
                                    headers={'Proxy-Authorization': 'Bearer ' + second}, send_error=Mock())
            self.direct.connect(fresh)
            relay.assert_awaited_once()
            self.assertEqual(relay.await_args.args[1].host, '192.0.2.9')

    def test_each_startup_request_scans_its_socket_once_and_reads_config_without_actor_lock(self):
        """两个 GET 和独立 CONNECT 各检查一次本连接，两个同步查询均允许会话锁被取得。@return 无。"""
        self.actor.changed = Condition(Lock())
        first = self.policy_http()
        second = self.policy_http()
        first.headers['X-Flower-Startup-Permit'] = second.headers['X-Flower-Startup-Permit'] = '1'
        proxy = self.actor.driver.launcher.direct_proxy

        def check_lock(*_):
            acquired = self.actor.changed.acquire(blocking=False)
            self.assertTrue(acquired)
            self.actor.changed.release()

        def read_proxy(reservation):
            check_lock()
            self.assertIs(reservation, self.claim.reservation)
            return proxy.return_value

        def check_peer(process, http):
            check_lock()
            self.assertIs(process, self.actor.process)
            self.assertIn(http, (first, second, tunnel))
            return True

        tunnel = SimpleNamespace(path='api.anthropic.com:443', headers={}, send_error=Mock())
        proxy.side_effect = read_proxy
        with patch('tui_direct._cli_peer', side_effect=check_peer) as peer, patch('tui_direct._relay') as relay:
            self.direct.policy(first)
            self.direct.policy(second)
            bearer = json.loads(first.wfile.getvalue())['tunnel_bearer']
            self.assertEqual(json.loads(second.wfile.getvalue())['tunnel_bearer'], bearer)
            tunnel.headers['Proxy-Authorization'] = 'Bearer ' + bearer
            self.direct.connect(tunnel)
        self.assertEqual([call.args[1] for call in peer.call_args_list], [first, second, tunnel])
        self.assertEqual(proxy.call_count, 3)
        relay.assert_awaited_once()
        self.assertFalse(self.step.claimed)

    def test_startup_observation_loses_authority_when_original_state_changes(self):
        """扫描后进程、预留、AT 或期限发生变化时，GET 与 CONNECT 都拒绝使用旧证明。@return 无。"""
        for request in ('permit', 'legacy', 'connect'):
            for change in ('replacement', 'exit', 'claim', 'access_token', 'credential_expiry', 'deadline'):
                with self.subTest(request=request, change=change):
                    self.setUp()
                    permit = self.policy_http()
                    permit.headers['X-Flower-Startup-Permit'] = '1'
                    with patch('tui_direct._cli_peer', return_value=True):
                        self.direct.policy(permit)
                    if request == 'connect':
                        http = SimpleNamespace(path='api.anthropic.com:443', send_error=Mock(),
                            headers={'Proxy-Authorization': 'Bearer ' + self.direct.startup_bearer})
                        entry = self.direct.connect
                    else:
                        http, entry = self.policy_http(), self.direct.policy
                        if request == 'permit':
                            http.headers['X-Flower-Startup-Permit'] = '1'
                    proxy = self.actor.driver.launcher.direct_proxy

                    def changed_proxy(_):
                        with self.actor.changed:
                            if change == 'replacement':
                                # 同一 PID 对应的新对象也不能继承旧 socket 证明。
                                self.actor.process = SimpleNamespace(pid=123, poll=Mock(return_value=None))
                            elif change == 'exit':
                                self.actor.process.poll.return_value = 0
                            elif change == 'claim':
                                self.actor.claim = SimpleNamespace(**vars(self.claim))
                            elif change == 'access_token':
                                self.claim.account_token = 'new-test-at'
                            elif change == 'credential_expiry':
                                self.claim.expires_at = 1
                            else:
                                self.claim.reservation['deadline_unix_ms'] = 1
                        return proxy.return_value

                    proxy.side_effect = changed_proxy
                    with patch('tui_direct._cli_peer', return_value=True) as peer, \
                            patch('tui_direct._policy_response') as fetch, patch('tui_direct._relay') as relay:
                        entry(http)
                    peer.assert_called_once()
                    http.send_error.assert_called_once_with(403 if request == 'connect' else 503)
                    fetch.assert_not_called()
                    relay.assert_not_awaited()
                    if change in ('replacement', 'claim', 'access_token'):
                        self.actor.abort.assert_not_called()

    def test_unobserved_config_replacement_invalidates_startup_tunnel(self):
        """配置先换代时，独立 CONNECT 读新配置，GET 重用同一连接归属证明后发新许可。@return 无。"""
        permit = self.policy_http()
        permit.headers['X-Flower-Startup-Permit'] = '1'
        launcher = self.actor.driver.launcher
        original = launcher.direct_proxy.return_value
        updated = 'socks5h://192.0.2.9:1090'
        with patch('tui_direct._cli_peer', return_value=True) as peer, patch('tui_direct._relay') as relay:
            self.direct.policy(permit)
            stale = self.direct.startup_bearer
            launcher.startup_proxy.side_effect = [(original, lambda: False), (updated, lambda: True)]
            tunnel = SimpleNamespace(path='api.anthropic.com:443', send_error=Mock(),
                headers={'Proxy-Authorization': 'Bearer ' + stale})
            self.direct.connect(tunnel)
            tunnel.send_error.assert_called_once_with(403)
            relay.assert_not_awaited()
            peer.assert_called_with(self.actor.process, tunnel)
            self.assertEqual(self.direct.startup_bearer, stale)

            fresh = self.policy_http()
            fresh.headers['X-Flower-Startup-Permit'] = '1'
            launcher.startup_proxy.side_effect = [(original, lambda: False), (updated, lambda: True)]
            self.direct.policy(fresh)
            self.assertNotEqual(json.loads(fresh.wfile.getvalue())['tunnel_bearer'], stale)
            self.assertEqual(peer.call_count, 3)

    def test_concurrent_proxy_change_cannot_publish_a_stale_startup_generation(self):
        """慢 GET 的配置观测在另一请求发出新许可后失效，旧 CONNECT 也拒绝继续。@return 无。"""
        entered, resume = Event(), Event()
        proxy = self.actor.driver.launcher.direct_proxy
        previous = proxy.return_value
        updated = 'socks5h://192.0.2.9:1090'

        def read_proxy(_):
            if not entered.is_set():
                entered.set()
                self.assertTrue(resume.wait(5))
                return previous
            return updated

        def permit():
            http = self.policy_http()
            http.headers['X-Flower-Startup-Permit'] = '1'
            self.direct.policy(http)
            return json.loads(http.wfile.getvalue())['tunnel_bearer']

        with patch('tui_direct._cli_peer', return_value=True) as peer, patch('tui_direct._relay') as relay, \
                ThreadPoolExecutor(max_workers=1) as pool:
            first = permit()
            proxy.side_effect = read_proxy
            earlier = pool.submit(permit)
            try:
                self.assertTrue(entered.wait(5))
                current = permit()
                self.assertNotEqual(first, current)
            finally:
                resume.set()
            self.assertEqual(earlier.result(5), current)
            self.assertEqual(peer.call_count, 3)
            self.assertEqual(self.direct.startup_proxy.host, '192.0.2.9')
            previous = updated
            entered.clear()
            resume.clear()
            tunnel = SimpleNamespace(path='api.anthropic.com:443', send_error=Mock(),
                headers={'Proxy-Authorization': 'Bearer ' + current})
            connecting = pool.submit(self.direct.connect, tunnel)
            try:
                self.assertTrue(entered.wait(5))
                updated = 'socks5h://192.0.2.10:1090'
                self.assertNotEqual(permit(), current)
            finally:
                resume.set()
            connecting.result(5)
            tunnel.send_error.assert_called_once_with(403)
            relay.assert_not_awaited()

    def test_policy_transport_preserves_conditional_reply_without_exposing_credentials_in_argv(self):
        """原生缓存的空 304 保留 ETag，代理和 AT 只经子进程 stdin 交付。@return 无。"""
        def query(arguments, **options):
            self.assertNotIn('Bearer fixture-at', str(arguments))
            self.assertNotIn('proxy-secret', str(arguments))
            self.assertIn(b'Bearer fixture-at', options['input'])
            self.assertIn(b'proxy-secret', options['input'])
            self.assertIn(b'https://api.anthropic.com/api/claude_code/policy_limits', options['input'])
            Path(arguments[arguments.index('--dump-header') + 1]).write_bytes(
                b'HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 304 Not Modified\r\nETag: original\r\n\r\n')
            return SimpleNamespace(returncode=0, stdout=b'304')

        with patch('tui_direct.run', side_effect=query):
            status, headers, body = _policy_response('http://user:proxy-secret@127.0.0.1:1234',
                [('Authorization', 'Bearer fixture-at'), ('If-None-Match', 'original')])
        self.assertEqual((status, body), (304, b''))
        self.assertIn((b'ETag', b'original'), headers)

    def test_startup_policy_rejects_foreign_process_secret_and_expired_credential(self):
        """策略读取沿原进程、会话密钥和账号凭据共同鉴权。@return 无。"""
        for fault in ('process', 'secret', 'credential', 'expired'):
            with self.subTest(fault=fault):
                http = self.policy_http()
                previous = self.claim.expires_at
                if fault == 'secret':
                    http.headers['X-Flower-Policy-Bearer'] = 'foreign'
                elif fault == 'credential':
                    http.headers['Authorization'] = 'Bearer foreign'
                elif fault == 'expired':
                    self.claim.expires_at = 1
                upstream = Mock()
                try:
                    with patch('tui_direct._cli_peer', return_value=fault != 'process'), \
                            patch('tui_direct._policy_response', upstream):
                        self.direct.policy(http)
                    http.send_error.assert_called_once_with(403)
                    upstream.assert_not_called()
                finally:
                    self.claim.expires_at = previous

    def test_startup_policy_failure_and_org_denial_wake_waiting_request(self):
        """上游失败及真实组织禁用均返回具体原因，模型发送保持零次。@return 无。"""
        for status, body, reason in (
            (403, b'{"error":{}}', 'HTTP 403'),
            (200, b'{"restrictions":{"allow_web_fetch":{"allowed":false}}}', '团队组织策略禁止插件联网'),
        ):
            with self.subTest(status=status):
                self.actor.abort.reset_mock()
                http = self.policy_http()
                with patch('tui_direct._cli_peer', return_value=True), patch('tui_direct._policy_response',
                        Mock(return_value=(status, [], body))):
                    self.direct.policy(http)
                failure = self.actor.abort.call_args.args[0]
                self.assertIsInstance(failure, ModelResponseError)
                self.assertEqual(failure.source, 'tui_session_before_model')
                self.assertTrue(failure.before_send)
                self.assertIn(reason, json.loads(failure.body)['error']['message'])
                self.assertIsNone(self.direct.ticket)

    def test_startup_metadata_preserves_official_optional_denial_and_fixed_path(self):
        """资料或托管设置的可选拒绝交给 CLI 处理，避免制造代理连接重试。@return 无。"""
        for local, remote, status in (('/oauth-profile', '/api/oauth/profile', 403),
                ('/managed-settings', '/api/claude_code/settings', 404)):
            http = self.policy_http()
            http.path = local
            body = b'{"error":{}}'
            upstream = Mock(return_value=(status, [], body))
            with patch('tui_direct._cli_peer', return_value=True), patch('tui_direct._policy_response', upstream):
                self.direct.policy(http)
            self.assertEqual(upstream.call_args.kwargs['path'], remote)
            http.send_response.assert_called_once_with(status)
            self.assertEqual(http.wfile.getvalue(), body)
            self.actor.abort.assert_not_called()

    def policy_http(self):
        """装配同一原生进程的策略请求。@return 可观察 HTTP 回执。"""
        return SimpleNamespace(path='/policy-limits', headers={'X-Flower-Policy-Bearer': self.direct.bearer,
            'Authorization': 'Bearer ' + self.claim.account_token}, wfile=BytesIO(),
            send_error=Mock(), send_response=Mock(), send_header=Mock(), end_headers=Mock())

    def test_293_transport_requires_current_managed_turn_and_one_matching_offer(self):
        """核对就绪、核心步骤、实际模型正文和回包票据的共同归属。@return 无。"""
        self.actor.cli_version = '2.1.293'
        direct = DirectModel(self.actor)
        direct.started.set()
        with self.assertRaises(DirectRejected):
            direct.transport('/transport/offer', self.offer)
        direct.authorize_turn({'turn':'other','step':2})
        with self.assertRaises(DirectRejected):
            direct.transport('/transport/offer', self.offer)
        direct.authorize_turn({'turn':'other','step':2,'close':True})
        direct.authorize_turn(self.scope)
        self.actor._main_request.return_value = False
        with self.assertRaises(DirectRejected):
            direct.transport('/transport/offer', self.offer)
        self.actor._main_request.return_value = True
        granted = direct.transport('/transport/offer', self.offer)
        with self.assertRaises(DirectRejected):
            direct.transport('/transport/offer', self.offer)
        with self.assertRaises(DirectRejected):
            direct.transport('/transport/status', {'ticket':'stale', 'status':200})
        direct.authorize_turn({**self.scope, 'close':True})
        with self.assertRaises(DirectRejected):
            direct.transport('/transport/status', {**granted, 'status':200})

    def test_web_search_reply_requires_its_started_transport_ticket(self):
        """搜索终态绑定已开流的单次出站票据。@return 无。"""
        body = {"model": self.step.native_model, "stream": True, "messages": [{"role": "user", "content": "查找来源"}],
                "tools": [{"type": "web_search_20250305", "name": "web_search"}]}
        self.actor.cli_version = "2.1.293"
        self.actor.web_search = WebSearch.from_request(body)
        self.actor.control_id = "search"
        self.actor.settings = {"model": body["model"]}
        self.claim.sent = True
        self.claim.model_betas = []
        self.step.native = None
        direct = DirectModel(self.actor)
        direct.started.set()
        direct.begin_web_search()
        permit = direct.transport("/transport/offer", {"url": MODEL_PATHS[0], "body": json.dumps(body)})
        ticket = permit["ticket"]
        observed = {"blocks": [{"type": "server_tool_use", "id": "srvtoolu_fixture"},
                               {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_fixture", "error_code": "unavailable"}],
                    "requests": 0}
        payload = {"ticket": ticket, "reply": {"usage": self.usage, "search": observed}}
        action = "/transport/web-search-reply"
        with self.assertRaises(DirectRejected):
            direct.transport(action, payload)
        direct.transport("/transport/status", {"ticket": ticket, "status": 200, "streaming": True})
        with self.assertRaises(DirectRejected):
            direct.transport(action, {**payload, "ticket": "stale"})
        direct.transport(action, payload)
        self.assertIsNone(direct.request_id)
        self.assertEqual(direct.web_search_evidence(), (self.usage, observed))
        with self.assertRaises(DirectRejected):
            direct.transport(action, payload)

    def test_repaired_history_pages_preserve_unicode_and_scope(self):
        """大回执按同一步分段取回，错误步骤无法读到历史。@return 无。"""
        self.direct.started.set()
        self.direct.step = self.step
        self.direct.retry_history = [{'role': 'user', 'content': '行🪷' * 180000}]
        self.direct.history_text = json.dumps(self.direct.retry_history, ensure_ascii=False)
        with self.assertRaises(DirectRejected):
            self.direct.recovery({'turn': 'foreign', 'step': 2})
        first = self.direct.recovery(self.scope)
        second = self.direct.recovery({**self.scope, 'offset': first['next']})
        self.assertIsNone(second['next'])
        self.assertEqual(json.loads(first['part'] + second['part']), self.direct.retry_history)

    def _signature_retry(self):
        self.actor.cli_version = '2.1.293'
        self.direct = self.actor.direct = DirectModel(self.actor)
        self.direct.started.set()
        self.direct.authorize_turn(self.scope)
        original = ModelResponseError(400, b'{"error":{"type":"invalid_request_error",'
                                      b'"message":"Invalid signature in thinking block"}}',
                                      source='managed_oauth_http', complete=True)
        history = [{'role': 'assistant', 'content': [
            {'type': 'thinking', 'thinking': '合成历史', 'signature': 'synthetic'}]}]
        body = {'model': self.step.native_model, 'stream': True, 'messages': history}
        repaired = {**body, 'messages': [{'role': 'assistant', 'content': [{'type': 'text', 'text': '合成历史'}]}]}
        self.claim.signature_exchange = Mock(return_value=(json.dumps(repaired).encode(), 'repair-attempt'))
        first = self.direct.transport('/transport/offer', {**self.offer, 'body': json.dumps(body)})
        with patch.object(self.direct, '_signature_error', return_value=original):
            self.direct.transport('/transport/status', {**first, 'status': 400})
        retry = self.direct.transport('/transport/offer', {**self.offer, 'body': json.dumps(repaired)})
        self.assertNotEqual(first['ticket'], retry['ticket'])
        return original, retry

    def test_signature_retry_failed_returns_original_400_before_upstream_reply(self):
        """重试已发许可且尚无上游回执时，失败回调唤醒本轮并交付原错误。@return 无。"""
        self.actor.failure = None
        self.actor._publish_control = Mock()
        self.actor.abort = MethodType(_Actor.abort, self.actor)
        original, _ = self._signature_retry()
        self.assertEqual(_Actor.callback(self.actor, '/failed', {}), {})
        self.assertTrue(self.actor.dead.is_set())
        self.assertIs(self.actor.failure, original)
        self.assertEqual(self.actor.failure.status, 400)

    def test_signature_retry_empty_refusal_after_http_200(self):
        """签名修复第二次回包已开流时，零块拒答保留本次私有证据。@return 无。"""
        self.claim.stream = True
        self.actor._publish = Mock()
        original, retry = self._signature_retry()
        self.claim.signature_exchange.assert_called_once()
        self.assertIs(self.direct.original_rejection, original)
        self.direct.transport('/transport/status', {**retry, 'status': 200, 'streaming': True})
        self.assertEqual(self.claim.repair_attempt_id, 'repair-attempt')
        self.assertTrue(self.claim.upstream_sse_opened)
        self.assertIsNone(self.direct.original_rejection)
        with self.assertRaises(ModelResponseError) as caught:
            _Actor.callback(self.actor, '/end', {**self.scope, 'answer': '', 'reason': 'refusal',
                                                'serverTools': 0, 'usage': None})
        error = caught.exception
        self.assertEqual((error.status, error.source), (502, 'local_provider_event'))
        evidence = json.loads(error.private_body)
        self.assertEqual(evidence['_tui_policy_evidence'], {'stop_reason': 'refusal'})
        self.assertEqual(evidence['_tui_upstream_http_status'], 200)
        self.actor._publish.assert_called_once_with([b': upstream ready\n\n'])
        self.assertFalse(self.step.started)
        self.assertIsNone(self.step.final)

    def test_control_failure_notice_keeps_pending_signature_rejection(self):
        """监护先收到独立通知时同样交付原签名拒绝。@return 无。"""
        self.actor.direct = self.direct
        self.actor.control_id = 'current'
        self.actor.completed_normally = False
        original = self.direct.original_rejection = ModelResponseError(400, b'')
        with TemporaryDirectory() as directory:
            notice = Path(directory) / 'failure.json'
            notice.write_text(json.dumps({'id': 'current', 'error': '原生模型步骤失败'}))
            notice.chmod(0o600)
            self.actor.control_failure_paths = (('hook_callback', notice),)
            _Actor._observe_control_failure(self.actor)
        self.actor.abort.assert_called_once_with(original, stage='hook_callback', reason='hook_error')

    def test_cache_ttl_uses_only_this_native_response_and_its_total(self):
        """相同用量的旧响应或错误档案不能为本轮补分档。@return 无。"""
        direct = self.direct
        direct.session_id = 'original'
        direct.request_id = 'req_current'
        split = {'ephemeral_5m_input_tokens': 3, 'ephemeral_1h_input_tokens': 7}
        usage = {'cache_creation_input_tokens': 10}
        with TemporaryDirectory() as root, patch('tui_direct.monotonic', side_effect=[0, 1] * 4):
            direct.transcript = Path(root) / 'original.jsonl'
            def record(request, session, total):
                row = {'type': 'assistant', 'requestId': request, 'sessionId': session,
                       'message': {'usage': {'cache_creation_input_tokens': total, 'cache_creation': split}}}
                direct.transcript.write_text(json.dumps(row) + '\n')
                direct.transcript.chmod(0o600)
            for request, session, total in [('req_other', 'original', 10), ('req_current', 'other', 10),
                                            ('req_current', 'original', 9)]:
                record(request, session, total)
                self.assertIsNone(direct._cache_split(usage))
            record('req_current', 'original', 10)
            self.assertEqual(direct._cache_split(usage), split)

    def test_agent_opening_usage_requires_the_current_process_response_and_permit(self):
        """首帧几项计数只来自本进程本次许可的 HTTPS 响应。@return 无。"""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "flower-agent-opening.json"
            self.direct.opening_path = path
            self.actor.process = SimpleNamespace(pid=25)
            split = {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 200}
            counts = {"input_tokens": 35, "output_tokens": 1, "cache_creation_input_tokens": 200,
                      "cache_read_input_tokens": 40000, "cache_creation": split}
            def record(pid, request, usage):
                path.write_text(json.dumps({"pid": pid, "request": request, "usage": usage}))
                path.chmod(0o600)
            record(25, "req_current", counts)
            self.direct.started.set()
            ticket = self.direct.permit(self.offer)["ticket"]
            self.direct.response({"ticket": ticket, "status": 200, "streaming": True, "requestId": "req_current"})
            self.assertIsNone(self.direct.opening_usage())
            for pid, request, usage in [(26, "req_current", counts), (25, "req_old", counts),
                                        (25, "req_current", {**counts, "output_tokens": -1})]:
                record(pid, request, usage)
                self.assertIsNone(self.direct.opening_usage())
            record(25, "req_current", counts)
            self._text("A")
            self.assertEqual(self.events[0]["message"]["usage"], counts)
            self.assertFalse(self.claim.opening_usage_placeholder)
            self.assertEqual(self.events[-1]["delta"]["text"], "A")

    def test_interrupted_tool_transport_requires_same_open_continuation(self):
        """只有原进程、本次响应和未关闭工具同时匹配时唤醒公开流。@return 无。"""
        self.actor.cli_version = "2.1.293"
        self.actor.process = SimpleNamespace(pid=25)
        self.claim.kind = "continuation"
        self.step.names.add("Bash")
        direct = DirectModel(self.actor)
        with TemporaryDirectory() as directory:
            direct.opening_path = Path(directory) / "flower-agent-opening.json"
            direct.started.set()
            direct.authorize_turn(self.scope)
            ticket = direct.transport("/transport/offer", self.offer)["ticket"]
            direct.transport("/transport/status", {
                "ticket": ticket, "status": 200, "streaming": True, "requestId": "req_current",
            })
            self.claim.stream = True
            self.step.observe({"type": "message_start", "message": {"content": []}})
            self.step.observe({"type": "content_block_start", "index": 0, "content_block": {
                "type": "tool_use", "id": "partial", "name": "Bash", "input": {},
            }})
            proof = direct.opening_path.with_name("flower-interrupted-tool.json")
            proof.write_text(json.dumps({"pid": 26, "request": "req_current"}))
            proof.chmod(0o600)
            direct.transport("/transport/interrupted-tool", {"request": "req_current"})
            proof.write_text(json.dumps({"pid": 25, "request": "req_current"}))
            direct.transport("/transport/interrupted-tool", {"request": "req_previous"})
            self.actor.abort.assert_not_called()
            direct.transport("/transport/interrupted-tool", {"request": "req_current"})
            self.actor.abort.assert_called_once()
            self.step.observe({"type": "content_block_stop", "index": 0})
            direct.transport("/transport/interrupted-tool", {"request": "req_current"})
            self.actor.abort.assert_called_once()

    def publish(self, batch):
        """记录客户端此刻可读的实际帧。@param batch 单事件数据。@return 无。"""
        self.events.extend(json.loads(frame.split(b'\ndata: ', 1)[1]) for frame in batch)

    def _start(self):
        self.direct.started.set()
        ticket = self.direct.permit(self.offer)['ticket']
        self.direct.response({'ticket': ticket, 'status': 200, 'streaming': True})
        return ticket

    def test_direct_response_passes_only_unique_quota_headers_from_its_ticket(self):
        """同一真实响应的额度窗口随原预留返回，重复字段不参与观察。"""
        self.direct.started.set()
        ticket = self.direct.permit(self.offer)['ticket']
        window = 'anthropic-ratelimit-unified-5h-utilization'
        repeated = 'anthropic-ratelimit-unified-7d-utilization'
        headers = [[window, '0.17'], [repeated, '0.29'], [repeated, '0.44'], ['x-unrelated', 'other']]
        self.claim.quota_headers = None
        with self.assertRaises(DirectRejected):
            self.direct.response({'ticket': 'other', 'status': 429, 'quotaHeaders': headers})
        self.assertIsNone(self.claim.quota_headers)
        self.direct.response({'ticket': ticket, 'status': 429, 'quotaHeaders': headers})
        self.assertEqual(self.claim.quota_headers, {window: '0.17'})
        error, = self.actor.abort.call_args.args
        self.assertEqual(error.quota_headers, self.claim.quota_headers)

    def test_model_error_is_bound_to_process_step_and_request_id(self):
        """核对脱敏字段、空错误体及与当前步骤无关的旧回执。@return 无。"""
        for case in ('match', 'stale_pid', 'stale_id', 'stale_status', 'missing', 'invalid_id'):
            with self.subTest(case=case), TemporaryDirectory() as folder:
                self.setUp()
                self.direct.opening_path = Path(folder) / 'flower-agent-opening.json'
                self.direct.started.set()
                ticket = self.direct.permit(self.offer)['ticket']
                record = {'pid': 123, 'request': 'req_Example', 'status': 400, 'type': 'invalid_request_error',
                          'reason': 'tool_pair', 'field': 'messages.1.content.0', 'private': 'synthetic-secret'}
                record.update({'stale_pid': {'pid': 124}, 'stale_id': {'request': 'req_Old'},
                               'stale_status': {'status': 429}}.get(case, {}))
                path = Path(folder) / 'flower-model-error.json'
                if case != 'missing':
                    path.write_text(json.dumps(record))
                    path.chmod(0o600)
                rid = 'invalid id' if case == 'invalid_id' else 'req_Example'
                self.direct.response({'ticket': ticket, 'status': 400, 'requestId': rid})
                (error,) = self.actor.abort.call_args.args
                body = json.loads(error.body)
                self.assertEqual(error.status, 400)
                self.assertEqual(body.get('request_id'), None if case == 'invalid_id' else rid)
                self.assertEqual(body['error']['type'], 'invalid_request_error' if case == 'match' else 'api_error')
                if case == 'match':
                    self.assertEqual(body['error']['message'], 'messages.1.content.0：工具调用与工具结果不匹配')
                self.assertNotIn(b'synthetic-secret', error.private_body)

    def _text(self, value):
        self.direct.observe({**self.scope, 'chunk': {'kind': 'text', 'index': 0, 'text': value}})

    def test_large_permit_body_claims_only_after_complete_reassembly(self):
        """大原生正文完整交接后只许可一次，Unicode、缓存及历史保持完整。@return 无。"""
        self.direct.started.set()
        body = {'stream': True, 'messages': [{'role': 'user', 'content': '合成🪶\n"' * 700000,
                                             'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}]}
        raw = json.dumps(body, ensure_ascii=False)
        pieces = [raw[offset:offset + 256 * 1024] for offset in range(0, len(raw), 256 * 1024)]
        for index, piece in enumerate(pieces):
            reply = self.direct.permit({'url': MODEL_PATHS[0], 'body_part': piece,
                                        'part': index, 'last': index == len(pieces) - 1})
            if index < len(pieces) - 1:
                self.assertEqual(reply, {})
                self.assertFalse(self.step.claimed)
                self.actor._main_request.assert_not_called()
        self.assertTrue(reply['ticket'])
        self.assertTrue(self.step.claimed)
        self.actor._main_request.assert_called_once_with(body, self.claim)
        self.assertEqual(self.direct.permit_parts, [])
        with self.assertRaises(DirectRejected):
            self.direct.permit({'url': MODEL_PATHS[0], 'body': raw})

    def test_permit_parts_follow_current_step_and_original_order(self):
        """分段沿原步骤归属，换轮后的尾段保持原发送保护。@return 无。"""
        self.direct.started.set()
        self.direct.permit({'url': MODEL_PATHS[0], 'body_part': '{', 'part': 0, 'last': False})
        next_step = WireStep([])
        next_step.native = ('next-turn', 0)
        self.actor.step = next_step
        with self.assertRaises(DirectRejected):
            self.direct.permit({'url': MODEL_PATHS[0], 'body_part': '}', 'part': 1, 'last': True})
        self.assertFalse(self.step.claimed)
        self.assertFalse(next_step.claimed)

    def test_permit_cannot_be_reused_or_moved_and_rejects_unbound_connect(self):
        """绑定确认前拒绝。每个实际模型步骤只认领一次。@return 无。"""
        with self.assertRaises(DirectRejected):
            self.direct.permit(self.offer)
        self.direct.started.set()
        with self.assertRaises(DirectRejected):
            self.direct.permit({**self.offer, 'url': 'https://wrong.invalid/v1/messages'})
        self.actor._main_request.return_value = False
        with self.assertRaises(DirectRejected):
            self.direct.permit(self.offer)
        self.actor._main_request.return_value = True
        ticket = self.direct.permit(self.offer)['ticket']
        self.actor.driver.launcher.direct_proxy.assert_called_once_with(self.claim.reservation)
        with self.assertRaises(DirectRejected):
            self.direct.permit(self.offer)
        with self.assertRaises(DirectRejected):
            self.direct.response({'ticket': 'other-round', 'status': 200})
        self.actor.process = None
        connection = SimpleNamespace(path='api.anthropic.com:443', headers={}, client_address=('127.0.0.1', 8042),
                                     send_error=Mock())
        self.direct.connect(connection)
        connection.send_error.assert_called_once_with(403)
        self.direct.response({'ticket': ticket, 'status': 200, 'streaming': True})
        with self.assertRaises(DirectRejected):
            self.direct.response({'ticket': ticket, 'status': 200})

    def test_only_effective_options_can_receive_egress_permit(self):
        """真实引擎应保留本轮参数。错误参数不消耗步骤或打开代理。@return 无。"""
        schema = {"type": "json_schema", "schema": {"additionalProperties": False, "type": "object"}}
        self.claim.direct_options = {"output_config": {"format": schema}, "temperature": 0.4}
        self.direct.started.set()
        for options in (
            {"output_config": {"effort": "low"}, "temperature": 0.4},
            {"output_config": {"format": schema}, "temperature": 0.5},
            {"output_config": {"format": {**schema, "schema": {"additionalProperties": 0, "type": "object"}}},
             "temperature": 0.4},
        ):
            with self.subTest(options=options), self.assertRaises(DirectRejected):
                self.direct.permit({**self.offer, "body": json.dumps({"stream": True, **options})})
        self.actor._advance_tool_receipts.assert_not_called()
        self.actor.room_lease.startup_finished.assert_not_called()
        self.assertFalse(self.step.claimed)
        self.actor.driver.launcher.direct_proxy.assert_not_called()
        body = json.dumps({"stream": True, "output_config": {"effort": "low", "format": schema}, "temperature": 0.4})
        self.direct.permit({**self.offer, "body": body})
        self.assertTrue(self.step.claimed)
        self.actor._advance_tool_receipts.assert_called_once_with()
        self.actor.room_lease.startup_finished.assert_called_once_with()

    def test_same_account_proxy_receives_direct_tunnel_once(self):
        """连接只使用认领时的原代理。连接重试不再次打开隧道。@return 无。"""
        self.direct.started.set()
        self.direct.permit(self.offer)
        connection = SimpleNamespace(path='api.anthropic.com:443', headers={}, send_error=Mock())
        with patch('tui_direct._cli_peer', return_value=True), patch('tui_direct._relay') as relay:
            self.direct.connect(connection)
            self.direct.connect(connection)
        relay.assert_awaited_once()
        self.assertEqual(relay.await_args.args[1].host, '192.0.2.8')
        connection.send_error.assert_called_once_with(403)

    def test_new_permit_replaces_live_tunnel_for_retry_and_next_step(self):
        """旧中继结束前允许重试与下一步各开一次隧道。@return 无。"""
        self.direct.started.set()
        self.direct.permit(self.offer)
        connections = [SimpleNamespace(path='api.anthropic.com:443', headers={}, send_error=Mock())
                       for _ in range(3)]

        async def check_tunnels():
            entered = [asyncio.Event() for _ in connections]
            release = asyncio.Event()

            async def relay(http, _proxy):
                entered[connections.index(http)].set()
                await release.wait()

            with patch('tui_direct._cli_peer', return_value=True), patch('tui_direct._relay', side_effect=relay):
                old = asyncio.create_task(self.direct._connect_model(connections[0]))
                await asyncio.wait_for(entered[0].wait(), 1)
                self.direct.retry_history = [{'role': 'user', 'content': '修复历史'}]
                self.direct.retry_attempt, self.direct.repair_tools = 'repair-attempt', (None, None)
                self.direct.original_rejection = ModelResponseError(400, b'')
                retry = {'model': self.step.native_model, 'stream': True, 'messages': self.direct.retry_history}
                ticket = self.direct.permit({**self.offer, 'body': json.dumps(retry)})
                retried = asyncio.create_task(self.direct._connect_model(connections[1]))
                await asyncio.wait_for(entered[1].wait(), 1)
                await asyncio.wait_for(old, 1)
                self.assertTrue(self.direct.tunnel_open)
                self.direct.response({**ticket, 'status': 200, 'streaming': True})
                self.assertIsNone(self.direct.original_rejection)

                self.actor.step = WireStep([])
                self.actor.step.native = ('turn', 3)
                self.direct.permit(self.offer)
                following = asyncio.create_task(self.direct._connect_model(connections[2]))
                await asyncio.wait_for(entered[2].wait(), 1)
                await asyncio.wait_for(retried, 1)
                self.assertTrue(self.direct.tunnel_open)
                duplicate = SimpleNamespace(path='api.anthropic.com:443', headers={}, send_error=Mock())
                await self.direct._connect_model(duplicate)
                duplicate.send_error.assert_called_once_with(403)
                release.set()
                await following

        asyncio.run(check_tunnels())
        self.assertFalse(self.direct.tunnel_open)

    def test_text_reaches_client_before_terminal_and_complete_usage(self):
        """首段在终态前发布。完整状态和累计用量按同一步关联。@return 无。"""
        self._start()
        self._text('A')
        self.assertEqual(self.events[-1]['delta']['text'], 'A')
        self.assertTrue(self.claim.opening_usage_placeholder)
        with self.assertRaises(DirectRejected):
            self.direct.observe({**self.scope, 'step': 1, 'chunk': {'kind': 'text', 'index': 0, 'text': 'wrong'}})
        self._text('B')
        self.direct.observe({**self.scope, 'chunk': {'kind': 'stop', 'stopReason': 'end_turn', 'usage': self.usage}})
        self.direct.close_response({**self.scope, 'answer': 'AB', 'reason': 'end_turn',
                                    'serverTools': 0, 'usage': self.usage})
        self.assertEqual(self.events[-1]['usage'], self.usage)
        self.assertIn(b'message_stop', self.step.final[0])

    def test_native_stop_sequence_returns_the_matching_delimiter(self):
        """真实结束原因与唯一原停止词能还原完整的 Messages 终态。"""
        self._start()
        self.claim.direct_options = {"stop_sequences": ["<end>"]}
        self._text("fixture")
        self.direct.observe({**self.scope, "chunk": {"kind": "stop", "stopReason": "stop_sequence", "usage": self.usage}})
        self.direct.close_response({**self.scope, "reason": "stop_sequence", "usage": self.usage,
                                    "answer": "fixture", "serverTools": 0})
        delta = next(event["delta"] for event in self.events if event["type"] == "message_delta")
        self.assertEqual(delta, {"stop_reason": "stop_sequence", "stop_sequence": "<end>"})

    def test_context_limit_requires_complete_text_without_pending_tools(self):
        """上下文到顶仍须核对原停止分片、用量、正文与工具归属。@return 无。"""
        reason = 'model_context_window_exceeded'
        for case in ('empty', 'text', 'missing_stop', 'usage_mismatch', 'pending_tool', 'server_tool'):
            with self.subTest(case=case):
                self.setUp()
                self._start()
                answer = '保留已生成的正文' if case == 'text' else ''
                if answer:
                    self._text(answer)
                if case == 'pending_tool':
                    self.step.names.add('Read')
                    self.actor.cold_history = None
                    self.direct.observe({**self.scope, 'chunk': {'kind': 'tool', 'index': 0,
                                                                 'id': 'pending', 'name': 'Read'}})
                if case != 'missing_stop':
                    self.direct.observe({**self.scope, 'chunk': {'kind': 'stop', 'stopReason': reason, 'usage': self.usage}})
                result = {**self.scope, 'answer': answer, 'reason': reason, 'serverTools': int(case == 'server_tool'),
                          'usage': {**self.usage, 'output_tokens': 20} if case == 'usage_mismatch' else self.usage}
                if case not in ('empty', 'text'):
                    with self.assertRaises(ModelResponseError) as caught:
                        self.direct.close_response(result)
                    self.assertEqual(caught.exception.status, 502)
                    self.assertIsNone(self.step.final)
                    continue
                self.direct.close_response(result)
                self.assertEqual(self.events[-1], {'type': 'message_delta',
                    'delta': {'stop_reason': reason, 'stop_sequence': None}, 'usage': self.usage})
                self.assertEqual(self.step.final, [b'event: message_stop\ndata: {"type":"message_stop"}\n\n'])

    def test_empty_context_uses_same_ticket_once_only_for_missing_cli_fields(self):
        """2.1.293 零块响应中的缺省字段取自同轮模型原流，矛盾的结果仍然失败。@return 无。"""
        action = '/transport/empty-context'
        reason = 'model_context_window_exceeded'
        for case in ('complete', 'no_proof', 'reason_conflict', 'usage_conflict', 'body_conflict', 'stream_error'):
            with self.subTest(case=case):
                self.setUp()
                self.actor.cli_version = '2.1.293'
                direct = DirectModel(self.actor)
                direct.started.set()
                direct.authorize_turn(self.scope)
                permit = direct.transport('/transport/offer', self.offer)
                receipt = {**permit, 'opening': {**self.usage, 'output_tokens': 1}, 'usage': self.usage}
                with self.assertRaises(DirectRejected):
                    direct.transport(action, receipt)
                direct.transport('/transport/status', {**permit, 'status': 200, 'streaming': True})
                with self.assertRaises(DirectRejected):
                    direct.transport(action, {**receipt, 'ticket': 'stale'})
                with self.assertRaises(DirectRejected):
                    direct.transport(action, {**receipt, 'usage': {'input_tokens': 37}})
                if case == 'stream_error':
                    direct.transport(action, {**permit, 'error': 'api_error'})
                    failure, = self.actor.abort.call_args.args
                    self.assertEqual((failure.status, failure.source), (502, 'local_provider_event'))
                    self.assertIsNone(self.step.final)
                    with self.assertRaises(DirectRejected):
                        direct.transport(action, receipt)
                    continue
                if case != 'no_proof':
                    direct.transport(action, receipt)
                    with self.assertRaises(DirectRejected):
                        direct.transport(action, receipt)
                direct.observe({**self.scope, 'chunk': {'kind': 'stop', 'stopReason': reason, 'usage': None}})
                result = {**self.scope, 'reason': 'end_turn' if case == 'reason_conflict' else None,
                          'usage': {'input_tokens': 1, 'output_tokens': 1} if case == 'usage_conflict' else None,
                          'answer': '额外内容' if case == 'body_conflict' else '', 'serverTools': 0}
                if case != 'complete':
                    with self.assertRaises(ModelResponseError):
                        direct.close_response(result)
                    self.assertIsNone(self.step.final)
                    continue
                self.assertEqual(direct.close_response(result)['reason'], reason)
                self.assertEqual([event['type'] for event in self.events], ['message_start', 'message_delta'])
                self.assertEqual(self.events[0]['message']['usage'], receipt['opening'])
                self.assertEqual(self.events[-1]['usage'], self.usage)
                self.assertEqual(self.events[-1]['delta']['stop_reason'], reason)

    def test_cut_and_empty_refusal_do_not_gain_content_or_terminal(self):
        """保留实际已交付分片。缺少完整来源时拒绝伪造末帧或计数。@return 无。"""
        public = {'type': 'error', 'error': {'type': 'api_error', 'message': 'V2 模型响应无效或提前终止'}}
        for stop_seen, usage, answer in ((False, None, ''), (True, None, ''), (True, self.usage, '未见的正文')):
            with self.subTest(stop_seen=stop_seen, usage=usage, answer=answer):
                self.setUp()
                self._start()
                if stop_seen:
                    self.direct.observe({**self.scope, 'chunk': {'kind': 'stop', 'stopReason': 'refusal', 'usage': usage}})
                with self.assertRaises(ModelResponseError) as caught:
                    self.direct.close_response({**self.scope, 'answer': answer, 'reason': 'refusal',
                                                'serverTools': 0, 'usage': usage})
                error = caught.exception
                self.assertEqual((error.status, error.source), (502, 'local_provider_event'))
                self.assertEqual(json.loads(error.body), public)
                self.assertEqual(json.loads(error.private_body), {**public,
                    '_tui_policy_evidence': {'stop_reason': 'refusal'}, '_tui_upstream_http_status': 200})
                self.assertEqual(self.events, [])
                self.assertIsNone(self.step.final)
        self.setUp()
        self._start()
        self._text('A')
        with self.assertRaises(ModelResponseError) as caught:
            self.direct.close_response({**self.scope, 'answer': 'A', 'reason': 'end_turn',
                                        'serverTools': 0, 'usage': self.usage})
        self.assertEqual(caught.exception.private_body, caught.exception.body)
        self.assertEqual([event['type'] for event in self.events],
                         ['message_start', 'content_block_start', 'content_block_delta'])
        self.assertIsNone(self.step.final)

    def test_complete_refusal_projects_terminal_with_or_without_text(self):
        """完整的拒答沿用真实用量和已交付内容，按正常消息结束。@return 无。"""
        for answer in ('', '拒答说明'):
            with self.subTest(answer=answer):
                self.setUp()
                self._start()
                if answer:
                    self._text(answer)
                self.direct.observe({**self.scope, 'chunk': {'kind': 'stop', 'stopReason': 'refusal', 'usage': self.usage}})
                self.direct.close_response({**self.scope, 'answer': answer, 'reason': 'refusal',
                                            'serverTools': 0, 'usage': self.usage})
                expected = ['message_start']
                if answer:
                    expected += ['content_block_start', 'content_block_delta', 'content_block_stop']
                    self.assertEqual(self.events[2]['delta'], {'type': 'text_delta', 'text': answer})
                expected.append('message_delta')
                self.assertEqual([event['type'] for event in self.events], expected)
                self.assertEqual(self.events[-1], {'type': 'message_delta',
                    'delta': {'stop_reason': 'refusal', 'stop_sequence': None}, 'usage': self.usage})
                self.assertEqual(self.step.final, [b'event: message_stop\ndata: {"type":"message_stop"}\n\n'])

    def test_live_thinking_precedes_signature_and_keeps_usage(self):
        """真实 200 先开流，公开思考与计数后再交同一块的签名及剩余文本。"""
        self.claim.stream = True
        self.actor._publish = Mock(side_effect=lambda batch: None if batch[0].startswith(b':') else self.publish(batch))
        self._start()
        self.actor._publish.assert_called_once_with([b': upstream ready\n\n'])
        self.assertFalse(self.step.started)
        with patch.object(self.direct, 'thinking_progress', side_effect=[(47, 'summarized'), (None, None)]):
            for text in ('', '原生'):
                self.direct.observe({**self.scope, 'chunk': {'kind': 'thinking', 'index': 0, 'text': text}})
        self.assertEqual([e['delta'] for e in self.events if 'delta' in e],
                         [{'type': 'thinking_delta', 'thinking': '', 'estimated_tokens': 47},
                          {'type': 'thinking_delta', 'thinking': '原生'}])
        self.direct.observe({**self.scope, 'blocks': [
            {'type': 'thinking', 'thinking': '原生片段', 'signature': 'fixture-signature', 'display': 'summarized'},
        ]}, signed=True)
        self.assertEqual(self.events[1]['content_block']['display'], 'summarized')
        deltas = [e['delta'] for e in self.events if 'delta' in e]
        self.assertEqual(''.join(d.get('thinking', '') for d in deltas), '原生片段')
        self.assertEqual(deltas[-1], {'type': 'signature_delta', 'signature': 'fixture-signature'})
        self.assertEqual(self.events[-1], {'type': 'content_block_stop', 'index': 0})

    def test_actual_signed_thinking_uses_public_signature_delta(self):
        """公开开块和增量可还原原版同一步签名。@return 无。"""
        self._start()
        source = {"type": "thinking", "thinking": "实收思考", "signature": "tui-fixture-signature"}
        self.direct.observe({**self.scope, "blocks": [source]}, signed=True)
        self.assertEqual(self.events[1]["content_block"], {"type": "thinking", "thinking": "", "signature": ""})
        self.assertEqual([frame["delta"] for frame in self.events[2:4]],
                         [{"type": "thinking_delta", "thinking": source["thinking"]},
                          {"type": "signature_delta", "signature": source["signature"]}])
        self.assertEqual(self.events[4], {"type": "content_block_stop", "index": 0})

    def test_chunked_offer_enforces_outbound_body_limit(self):
        """分段 /transport/offer 在 128 MiB 出站预算内重组，超限时拒绝并清空暂存分段。@return 无。"""
        self.assertEqual(tui_direct.OUTBOUND_BODY_LIMIT, 128 * 1024 * 1024)
        self.direct.started.set()
        self.direct.authorized_turn = (self.step, self.step.native)
        with patch.object(tui_direct, 'OUTBOUND_BODY_LIMIT', 32):
            self.assertEqual(
                self.direct.permit({'url': MODEL_PATHS[0], 'body_part': '{"a":"' + 'x' * 16, 'part': 0, 'last': False}, scoped=True),
                {},
            )
            with self.assertRaisesRegex(DirectRejected, '原生正文分段超出上限'):
                self.direct.permit({'url': MODEL_PATHS[0], 'body_part': 'y' * 20 + '"}', 'part': 1, 'last': True}, scoped=True)
        self.assertEqual((self.direct.permit_step, self.direct.permit_parts, self.direct.permit_bytes), (None, [], 0))

    def test_transport_safeguard_results_projects_on_stream_and_deferred_usage_and_resets(self):
        """2.1.293 真实 safeguard_results 经单次票据交付并在常规/延迟用量终态原样透传，重发与换轮清零。@return 无。"""
        results = [{
            'type': 'dangerous_tool_use',
            'status': {'type': 'available', 'tool_uses': {'toolu_1': {'type': 'evaluated', 'outcome': 'not_flagged'}}},
        }]
        self.direct.transport_bearer = 'bearer-293'
        self.direct.started.set()
        self.direct.authorized_turn = (self.step, self.step.native)
        body = json.dumps({'model': 'claude-opus-5-5', 'stream': True,
                           'messages': [{'role': 'user', 'content': 'hi'}]})
        ticket = self.direct.transport('/transport/offer', {'url': MODEL_PATHS[0], 'body': body})['ticket']
        self.direct.transport('/transport/status', {
            'ticket': ticket, 'status': 200, 'streaming': True, 'requestId': 'req_SG293', 'quotaHeaders': [],
        })
        # 票据错误或非法结构拒绝
        with self.assertRaises(DirectRejected):
            self.direct.transport('/transport/safeguard-results', {'ticket': 'wrong', 'results': results})
        with self.assertRaises(DirectRejected):
            self.direct.transport('/transport/safeguard-results', {'ticket': ticket, 'results': 'bad'})
        # 正确票据单次消费，重复提交被拒绝
        self.assertEqual(
            self.direct.transport('/transport/safeguard-results', {'ticket': ticket, 'results': results}),
            {},
        )
        with self.assertRaises(DirectRejected):
            self.direct.transport('/transport/safeguard-results', {'ticket': ticket, 'results': results})
        # 延迟用量场景：final_usage 保留 delta.safeguard_results
        deferred_usage = {**self.usage, 'cache_creation_input_tokens': 10}
        self.direct.transcript = Path('/tmp/unused-transcript')
        self._text('ok')
        self.direct.observe({**self.scope, 'chunk': {'kind': 'stop', 'stopReason': 'end_turn', 'usage': deferred_usage}})
        self.direct.close_response({**self.scope, 'answer': 'ok', 'reason': 'end_turn',
                                    'serverTools': 0, 'usage': deferred_usage})
        with patch.object(self.direct, '_cache_split', return_value={'ephemeral_5m_input_tokens': 10, 'ephemeral_1h_input_tokens': 0}):
            final_frame = self.direct.projection.final_usage().decode()
        payload = json.loads(final_frame.split('data: ', 1)[1].strip())
        self.assertEqual(payload['delta']['safeguard_results'], results)
        self.assertEqual(payload['usage']['cache_creation'], {'ephemeral_5m_input_tokens': 10, 'ephemeral_1h_input_tokens': 0})
        # release_completed 清零旧状态
        self.direct.release_completed(self.claim)
        self.assertIsNone(self.direct.safeguard_ticket)
        self.assertIsNone(self.direct.safeguard_results)

