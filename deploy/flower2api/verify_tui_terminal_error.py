"""用正式内核 worker、发送器及网关复验首步拒绝、停滞错误体和原进程工具续轮。"""
from argparse import ArgumentParser
from pathlib import Path
from socket import if_nameindex
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from unittest.mock import patch
from uuid import uuid4
import json

import verify_tui_cold_history as fixture
import verify_tui_cli_selection as selection
from build_tui_kernel import build
from verify_tui_final_tls import call, wait_for
from verify_tui_installed_direct_stock import install_stock_policy
import tui_kernel_catalog as catalog


def main():
    """安装指定源码的内核，在无外网的容器内运行合成模型。@return 无。"""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=fixture.ROOT)
    parser.add_argument('--case', choices=('large', 'stalled', 'ordinary', 'warm'), required=True)
    parser.add_argument('--stream', action='store_true')
    args = parser.parse_args()
    assert Path('/.dockerenv').is_file() and {name for _, name in if_nameindex()} == {'lo'}
    fixture.install_source(args.source)
    root = catalog.ROOT
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    assert not (root / 'catalog.json').exists()
    version = build(args.source, root / 'bundles')
    (root / 'catalog.json').write_bytes(catalog.canonical({'abi': catalog.ABI, 'default': version, 'versions': [version]}))

    received_headers = Event()
    sent = []
    original_json = fixture.response_json

    def rejection(body):
        """仅拒绝验收选定的模型步骤。@param body 实际模型入参。@return 合成标准错误或空。"""
        if args.case == 'warm' and not fixture.find_blocks(body, 'tool_use_id', fixture.NEW_ID):
            return None
        if args.case == 'large':
            # 原策略明确禁止恢复。包含历史与大工具声明的请求应得到终态，模型只应收到一次请求。
            return {'type': 'invalid_request_error', 'message': 'messages.1.content.0: Invalid signature in thinking block',
                    'code': 'content_policy'}
        return {'type': 'invalid_request_error', 'message': 'messages.1.content.0: tool_use without tool_result: private-fixture'}

    def respond(handler, payload, *, status=200, headers=None):
        """控制模型端连接的关闭时点。@param handler 连接。@param payload 合成正文。@param status 状态码。@param headers 响应头。@return 无。"""
        if status != 400 or handler.path.partition('?')[0] != '/v1/messages':
            return original_json(handler, payload, status=status, headers=headers)
        raw = json.dumps(payload).encode()
        handler.send_response(400)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Content-Length', str(len(raw)))
        handler.send_header('request-id', 'req_TerminalError')
        handler.end_headers()
        sent.append(monotonic())
        print(json.dumps({'model_status': status, 'case': args.case}), flush=True)
        handler.wfile.write(raw[:1] if args.case == 'stalled' else raw)
        handler.wfile.flush()
        received_headers.wait(35)

    def check(manage, token, account, received, model, tool, tool_args, answer, signed, cold_sender):
        """经公开 API 检查终态、时序、归属和模型投递次数。@return 本次验收耗时与计数。"""
        session = {'x-session-id': str(uuid4()), 'User-Agent': 'flower2api-error-test/1'}
        body = {'model': model, 'messages': [{'role': 'user', 'content': '合成首轮'}], 'max_tokens': 128,
                'thinking': {'type': 'adaptive'}, 'stream': args.stream}
        if args.case == 'large':
            history = 'Synthetic history paragraph with several words.\n' * 64
            body['tools'] = [{**tool, 'description': 'Synthetic tool documentation.\n' * 48000}]
            body['messages'] = [{'role': 'user', 'content': history},
                                {'role': 'assistant', 'content': [signed, {'type': 'text', 'text': '历史回复'}]},
                                {'role': 'user', 'content': '合成末轮'}]
        if args.case == 'warm':
            body.update(tools=[tool], stream=False)
            status, raw = call(18090, 'POST', '/v1/messages', token, body, session)
            assert status == 200
            first = json.loads(raw)
            issued, = [b for b in first['content'] if b['type'] == 'tool_use']
            body['messages'] += [{'role': 'assistant', 'content': first['content']}, {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': issued['id'], 'content': answer}]}]
            body['stream'] = args.stream
        before = len(received)
        observed = []

        def got_headers(response):
            observed.append((monotonic(), response.getheader('x-cc2api-request-id')))
            received_headers.set()
        try:
            status, raw = call(18090, 'POST', '/v1/messages', token, body, session, observe_headers=got_headers)
        finally:
            received_headers.set()
        assert status == 400 and len(received) == before + 1
        (at, rid), = observed
        start, = sent
        public = json.loads(raw)
        assert public['type'] == 'error' and public['request_id'] == 'req_TerminalError', public
        assert b'private-fixture' not in raw and 'code' not in public['error'], public
        assert 0 <= at - start < 5, (args.case, at - start)
        if args.case == 'large':
            assert public['error']['message'] == '上游按内容政策拒绝了请求', public
        if args.case in ('ordinary', 'warm'):
            assert public['error'] == {'type': 'invalid_request_error', 'message': 'messages.1.content.0：工具调用与工具结果不匹配'}, public

        def finished():
            detail = manage('GET', 'request-diagnostics/' + rid)
            return detail if detail['request'].get('finished_at') and detail['attempts'] else None
        detail = wait_for(finished)
        attempt, = detail['attempts']
        assert attempt['status_code'] == 400 and detail['request']['context']['tui_confirmed_model_responses'] == 1
        assert attempt['upstream_request_id'] == public['request_id'], attempt['upstream_request_id']
        return {'upstream_request_id': public['request_id'], 'request_bytes': len(json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()),
                'case': args.case, 'stream': args.stream, 'http_status': status, 'model_posts': len(received)-before,
                'model_to_public_ms': round(1000*(at-start), 1), 'public_error_type': public['error']['type'], 'kernel': version}

    with patch.object(selection, 'check', check), patch.object(selection, 'rejection', rejection), \
            patch.object(fixture, 'response_json', respond), TemporaryDirectory() as folder:
        result = fixture.verify(Path('/verification/claude-code-gateway'), Path('/verification/account-sender'),
                                Path(folder), direct_versions=True, stock_managed_policy=install_stock_policy)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
