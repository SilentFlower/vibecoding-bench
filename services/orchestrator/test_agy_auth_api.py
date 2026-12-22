"""在实际ASGI路由验证AGY内部鉴权、准入与脱敏响应，原生调用使用替身。"""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from requests.exceptions import ReadTimeout

import main
from agy_auth import AgyOperationBusy


class AgyAuthApiTests(unittest.TestCase):
    """保持既有服务鉴权与错误反馈合同。"""

    def test_cleanup_loop_runs_before_wait_and_cancels_cleanly(self):
        """重启首轮立即核对原操作，关闭沿原异步生命周期取消。@return 无。"""
        manager=Mock()
        with patch.object(main,'_agy_auth_manager',manager), patch('main.asyncio.sleep',AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError): asyncio.run(main._agy_auth_cleanup_loop())
        manager.cleanup.assert_called_once()

    def test_service_auth_and_fixed_errors_do_not_echo_private_input(self):
        """错误只返回固定文本，正确服务证明才进入驱动。@return 无。"""
        secret='synthetic-agy-service-token-'*2
        manager=Mock()
        manager.handle.return_value={'phase':'ready'}

        async def run():
            """执行实际中间件及内部路由。@return 无。"""
            transport=httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport,base_url='http://synthetic.test') as client:
                path='/internal/v3/agy-auth/exchange'
                response=await client.post(path,json={'code':'synthetic-private-code'})
                self.assertEqual(response.status_code,401)
                manager.handle.assert_not_called()
                headers={'Authorization':'Bearer '+secret}
                response=await client.post(path,headers=headers,json={'session_id':'a'*32,'code':'synthetic-private-code'})
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.json(),{'phase':'ready'})
                manager.handle.side_effect=ValueError('synthetic-private-code')
                response=await client.post(path,headers=headers,json={'session_id':'a'*32,'code':'synthetic-private-code'})
                self.assertEqual(response.status_code,503)
                self.assertNotIn('synthetic-private-code',response.text)
                response=await client.post(path,headers=headers,content=b'{"code":"synthetic-private-code"')
                self.assertEqual(response.status_code,503)
                self.assertNotIn('synthetic-private-code',response.text)

        with patch.dict(os.environ,{'V3_INTERNAL_TOKEN':secret}), patch.multiple(main,V3_ENABLED=True,
                account_runtime=SimpleNamespace(),_agy_auth_manager=manager):
            asyncio.run(run())

    def test_v3_agy_auth_logs_sanitized_warning_without_leaking_secrets(self):
        """错误返回 503 前输出脱敏结构化告警日志，绝不泄露凭据、授权码或代理账密。@return 无。"""
        secret = 'synthetic-agy-service-token-' * 2
        headers = {'Authorization': 'Bearer ' + secret}
        sensitive_tokens = (
            secret,
            'ya29.synthetic-access-token',
            '1//synthetic-refresh-token',
            'synthetic-proxy-user',
            'synthetic-proxy-pass',
            'http://synthetic-proxy-user:synthetic-proxy-pass@proxy.example.test:8080',
            'synthetic-oauth-code',
            'synthetic-account-id-secret',
            'Bearer-path-secret-token',
        )
        sensitive_body = {
            'operation_id': 'a' * 32,
            'account_id': 42,
            'generation': 3,
            'document': {
                'auth_method': 'consumer',
                'token': {
                    'access_token': 'ya29.synthetic-access-token',
                    'refresh_token': '1//synthetic-refresh-token',
                    'expiry': '2099-01-01T00:00:00Z',
                },
            },
            'proxy_url': 'http://synthetic-proxy-user:synthetic-proxy-pass@proxy.example.test:8080',
        }

        async def run():
            """依次验证未就绪、安全业务错误、敏感异常、畸形载荷及非法路径参数。@return 无。"""
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url='http://synthetic.test') as client:
                # 1. 未就绪分支：V3 关闭或运行时未初始化
                with patch.multiple(main, V3_ENABLED=False, account_runtime=None), \
                        self.assertLogs('main', level='WARNING') as logs:
                    response = await client.post('/internal/v3/agy-auth/verify', headers=headers, json={})
                self.assertEqual(503, response.status_code)
                self.assertEqual('AGY 管理能力尚未就绪', response.json()['detail'])
                self.assertEqual(
                    ['AGY 原生操作失败 action=verify account_id=None error_type=HTTPException reason=AGY 管理能力尚未就绪'],
                    [record.getMessage() for record in logs.records],
                )

                # 2. 白名单内的固定中文业务错误（带 account_id）
                manager = Mock()
                safe_cases = (
                    (ValueError('AGY 账号状态服务未就绪'), 'ValueError', 'AGY 账号状态服务未就绪'),
                    (AgyOperationBusy('AGY 原操作仍在进行，请读取原会话'), 'AgyOperationBusy', 'AGY 原操作仍在进行，请读取原会话'),
                    (RuntimeError('平台正在维护，等待本次更新完成'), 'RuntimeError', '平台正在维护，等待本次更新完成'),
                )
                with patch.multiple(main, V3_ENABLED=True, account_runtime=SimpleNamespace(), _agy_auth_manager=manager):
                    for error, expected_type, expected_reason in safe_cases:
                        with self.subTest(case='safe', error_type=expected_type):
                            manager.handle.side_effect = error
                            with self.assertLogs('main', level='WARNING') as logs:
                                response = await client.post(
                                    '/internal/v3/agy-auth/refresh', headers=headers, json=sensitive_body)
                            self.assertEqual(503, response.status_code)
                            messages = [record.getMessage() for record in logs.records]
                            self.assertEqual([
                                f'AGY 原生操作失败 action=refresh account_id=42 '
                                f'error_type={expected_type} reason={expected_reason}'
                            ], messages)
                            for marker in sensitive_tokens:
                                self.assertNotIn(marker, messages[0])
                                self.assertNotIn(marker, response.text)

                    # 3. 含敏感信息的未白名单异常：仅输出异常类名，严禁输出正文
                    unsafe_cases = (
                        (ValueError('Authorization: Bearer ya29.synthetic-access-token refresh_token=1//synthetic-refresh-token'), 'ValueError'),
                        (RuntimeError('proxy_url=http://synthetic-proxy-user:synthetic-proxy-pass@proxy.example.test:8080 code=synthetic-oauth-code'), 'RuntimeError'),
                        (ReadTimeout('http://synthetic-proxy-user:synthetic-proxy-pass@proxy.example.test:8080'), 'ReadTimeout'),
                    )
                    for error, expected_type in unsafe_cases:
                        with self.subTest(case='unsafe', error_type=expected_type):
                            manager.handle.side_effect = error
                            with self.assertLogs('main', level='WARNING') as logs:
                                response = await client.post(
                                    '/internal/v3/agy-auth/refresh', headers=headers, json=sensitive_body)
                            self.assertEqual(503, response.status_code)
                            messages = [record.getMessage() for record in logs.records]
                            self.assertEqual([
                                f'AGY 原生操作失败 action=refresh account_id=42 error_type={expected_type}'
                            ], messages)
                            for marker in sensitive_tokens:
                                self.assertNotIn(marker, messages[0])
                                self.assertNotIn(marker, response.text)

                    # 4. 畸形 JSON：记录 JSONDecodeError 且不透出原始授权码
                    with self.assertLogs('main', level='WARNING') as logs:
                        response = await client.post(
                            '/internal/v3/agy-auth/exchange',
                            headers=headers,
                            content=b'{"code":"synthetic-oauth-code"',
                        )
                    self.assertEqual(503, response.status_code)
                    messages = [record.getMessage() for record in logs.records]
                    self.assertEqual(
                        ['AGY 原生操作失败 action=exchange account_id=None error_type=JSONDecodeError'],
                        messages,
                    )
                    self.assertNotIn('synthetic-oauth-code', messages[0])

                    # 5. 超大请求体：记录固定摘要输入超限且不透出载荷
                    oversized = b'{"token":"ya29.synthetic-access-token","pad":"' + b'x' * 66000 + b'"}'
                    with self.assertLogs('main', level='WARNING') as logs:
                        response = await client.post(
                            '/internal/v3/agy-auth/verify', headers=headers, content=oversized)
                    self.assertEqual(503, response.status_code)
                    messages = [record.getMessage() for record in logs.records]
                    self.assertEqual(
                        ['AGY 原生操作失败 action=verify account_id=None error_type=ValueError reason=输入超限'],
                        messages,
                    )
                    self.assertNotIn('ya29.synthetic-access-token', messages[0])

                    # 6. 非法 action 路径参数与非整型 account_id：均被脱敏
                    manager.handle.side_effect = ValueError('AGY 管理输入无效')
                    with self.assertLogs('main', level='WARNING') as logs:
                        response = await client.post(
                            '/internal/v3/agy-auth/Bearer-path-secret-token',
                            headers=headers,
                            json={'account_id': 'synthetic-account-id-secret'},
                        )
                    self.assertEqual(503, response.status_code)
                    messages = [record.getMessage() for record in logs.records]
                    self.assertEqual(
                        ['AGY 原生操作失败 action=invalid account_id=None error_type=ValueError reason=AGY 管理输入无效'],
                        messages,
                    )
                    for marker in sensitive_tokens:
                        self.assertNotIn(marker, messages[0])

        with patch.dict(os.environ, {'V3_INTERNAL_TOKEN': secret}):
            asyncio.run(run())

    def test_get_agy_auth_manager_initializes_with_hostname_lookup_only(self):
        """验证清理循环与管理路由共用 _get_agy_auth_manager，且不再注入已移除的多版本解析回调。@return 无。"""
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            runtime = SimpleNamespace(
                data=Path(folder), client=Mock(), image='img', network='net',
            )
            self.assertFalse(hasattr(main, '_agy_account_source_version'))
            (Path(folder) / 'agy-auth').mkdir(mode=0o700)
            with patch.multiple(main, account_runtime=runtime, _agy_auth_manager=None,
                                BENCH_DATA=Path(folder), HOST_BENCH_DATA=Path(folder)):
                created = main._get_agy_auth_manager(require_existing_dir=True)
                self.assertIsNotNone(created)
                self.assertIs(created.hostname_lookup, main._agy_account_hostname)
                self.assertEqual('1.6.1', created._resolve_source_version({'kind': 'quota', 'account_id': 11}))

    def test_v3_agy_auth_exchange_maps_whitelisted_client_errors_to_400(self):
        """exchange 动作命中 3 条固定业务拒收文案时返回 HTTP 400 与原固定中文 detail，其余错误仍返回 503 通用文案。@return 无。"""
        from agy_auth import EXCHANGE_CLIENT_ERRORS
        secret = 'synthetic-agy-exchange-token-' * 2
        headers = {'Authorization': 'Bearer ' + secret}
        fake_runtime = SimpleNamespace(client=Mock(), image='img', network='net')

        async def run():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url='http://synthetic.test') as client:
                for message in sorted(EXCHANGE_CLIENT_ERRORS):
                    driver.handle.side_effect = ValueError(message)
                    resp = await client.post('/internal/v3/agy-auth/exchange', headers=headers,
                                             json={'session_id': 'a' * 32, 'code': 'synthetic-code'})
                    self.assertEqual(400, resp.status_code)
                    self.assertEqual(message, resp.json()['detail'])

                # 非白名单错误（含敏感正文）绝不透出 400，仍收口为 503 固定文案。
                driver.handle.side_effect = ValueError('raw secret http://user:pass@proxy')
                resp = await client.post('/internal/v3/agy-auth/exchange', headers=headers,
                                         json={'session_id': 'a' * 32, 'code': 'synthetic-code'})
                self.assertEqual(503, resp.status_code)
                self.assertNotIn('pass', resp.text)
                self.assertEqual('AGY 原生操作未完成，请核对原会话或凭据操作', resp.json()['detail'])

        driver = Mock()
        with (patch.dict(os.environ, {'V3_INTERNAL_TOKEN': secret}),
              patch.multiple(main, V3_ENABLED=True, account_runtime=fake_runtime, _agy_auth_manager=driver)):
            asyncio.run(run())



if __name__=='__main__':
    unittest.main()
