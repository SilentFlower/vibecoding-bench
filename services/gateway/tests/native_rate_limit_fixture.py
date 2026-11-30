"""以回环私有 sender 验证 native 的429分类、换号及原请求截止。"""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer

from native_signature_fixture import Handler


class RateLimitHandler(Handler):
    """复用隔离绑定协议，为每次原生提交提供确定的限流响应。"""

    records = []

    def do_POST(self):
        """按场景返回明确429或成功，并记录实际提交身份。@return None。"""
        submission = json.loads(self.rfile.read(int(self.headers['content-length'])))
        body = submission['input']['body']
        label = body['messages'][0]['content']
        account_id = submission['request']['account_id']
        previous = sum(record['label'] == label and record['account_id'] == account_id
                       for record in self.records)
        primary = submission['bearer'].startswith('synthetic-primary-')
        self.records.append({'label': label, 'account_id': account_id,
                             'id': submission['request']['request_id'],
                             'version': submission.get('source_version', '2.1.293'),
                             'device_id': submission['device_id'], 'body': body})
        observation = {'schema_version': 1, 'source_version': submission.get('source_version', '2.1.293'),
                       'parameters': {'model': body['model'], 'stream': body.get('stream'),
                                      'max_tokens': body.get('max_tokens')},
                       'session_id': json.loads(body['metadata']['user_id'])['session_id'],
                       'previous_message_id': None,
                       'body_sha256': hashlib.sha256(json.dumps(body).encode()).hexdigest()}
        headers = {'x-v3-native-observation': base64.b64encode(json.dumps(observation).encode()).decode(),
                   'request-id': f'req_rate_limit_{len(self.records)}'}
        if label.startswith(('unknown-', 'fork-v1-unknown-')):
            self.reply(502, {}, {'x-v3-transport-error': 'unknown'})
            return
        if label.startswith('business-'):
            self.reply(429, {'type': 'error', 'error': {'type': 'rate_limit_error',
                                                       'message': 'long context requires usage credits'}}, headers)
            return
        if label.startswith('signature-capacity-') and any(
                block.get('type') in ('thinking', 'redacted_thinking')
                for message in body['messages'] if isinstance(message.get('content'), list)
                for block in message['content']):
            self.reply(400, {'error': {'type': 'invalid_request_error',
                                      'message': 'Invalid signature in thinking block'}}, headers)
            return
        rejected = (label.startswith(('capacity-', 'fable-', 'restricted-', 'signature-capacity-')) and primary
                    or label.startswith(('deadline-', 'exhausted-', 'cancel-'))
                    or label.startswith('transient-') and primary and previous == 0)
        if rejected:
            if label.startswith(('capacity-', 'exhausted-', 'restricted-', 'signature-capacity-')):
                headers['retry-after'] = '60'
            self.reply(429, {'type': 'error', 'error': {'type': 'rate_limit_error',
                                                       'message': 'synthetic capacity rejection'}}, headers)
            return
        self.reply(200, {'id': 'msg_rate_limit', 'type': 'message', 'role': 'assistant',
                         'model': body['model'], 'content': [{'type': 'text', 'text': '合成成功'}],
                         'stop_reason': 'end_turn', 'usage': {'input_tokens': 2, 'output_tokens': 1}}, headers)


class TuiQuotaHandler(RateLimitHandler):
    """用正式 V2 私有报文提供合成状态、预留和模型响应。"""

    pending = {}
    records = []
    lock = threading.Lock()

    def do_GET(self):
        """按账号返回各自独立的正式路径和 V2 能力。@return None。"""
        if self.path.startswith('/internal/v3/transport/'):
            account = int(self.path.rsplit('/', 1)[1].split('?')[0])
            environment = f'{account:032x}'
            deployment = hashlib.sha256(b'native-repair-fixture').hexdigest()[:12]
            endpoint = (f'http://127.0.0.1:{self.server.server_port}/cluster-transports/v2/'
                        f'{deployment}/{"b" * 32}/{environment}/1')
            self.reply(200, {'account_id': account, 'environment_id': environment, 'generation': 1,
                'endpoint': endpoint, 'secret': 'synthetic-private-secret' * 2,
                'release_id': 'native-repair-fixture'})
        elif self.path.endswith('/internal/status'):
            environment = self.path.split('/')[-4]
            self.reply(200, {'environment_id': environment, 'generation': 1, 'active': 0,
                'tui_v2': {'account_id': int(environment, 16), 'release_id': 'native-repair-fixture',
                           'protocol': 1, 'ready': True, 'idle': True, 'event_source': 'local_unix',
                           'direct_https_protocol': 1}})
        elif self.path.endswith('/internal/native/status'):
            environment = self.path.split('/')[-5]
            self.reply(200, {'raw_input_protocol': 1, 'environment_id': environment,
                            'generation': 1, 'versions': {'2.1.293': {'available': True}}})
        else:
            super().do_GET()

    def do_POST(self):
        """记录实际模型提交并提供可信或本地的拒绝响应。@return None。"""
        if '/internal/tui-v2/' not in self.path:
            return super().do_POST()
        action = self.path.rsplit('/', 1)[1]
        identity = json.loads(base64.b64decode(self.headers['x-v3-tui-reservation']))
        reservation = identity['reservation_id']
        account = identity['account_id']
        if action == 'prepare':
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            label = body['messages'][0]['content']
            if label.startswith('prepare-limited-'):
                self.reply(429, {})
                return
            handoff = 'continuation' if label.startswith(('receipt-quota-', 'receipt-closed-')) else 'new'
            with self.lock:
                self.pending[reservation] = (label, body, handoff)
            self.send_response(204)
            for name, value in {
                'x-v3-tui-handoff-kind': handoff,
                'x-v3-tui-managed-oauth': '1',
                'x-v3-tui-oauth-file': '1',
                'x-v3-tui-direct-https': '1',
                'x-v3-tui-preferred-cli': '2.1.293',
                'x-v3-tui-input-policy': '1',
                'x-v3-tui-body-policy': '1',
            }.items():
                self.send_header(name, value)
            self.end_headers()
            return
        if action == 'cancel':
            with self.lock:
                self.pending.pop(reservation, None)
            self.reply(200, {})
            return
        assert action == 'send'
        credentials = json.loads(base64.b64decode(self.headers['x-v3-tui-oauth-file']))
        assert credentials['access_token'] == f'synthetic-v2-access-{account}'
        with self.lock:
            label, body, handoff = self.pending.pop(reservation)
            record = {'label': label, 'account_id': account, 'reservation': reservation, 'handoff': handoff}
            self.records.append(record)
        headers = {'x-v3-tui-message-id-mode': 'gateway'}
        if label.startswith('fork-unknown-') and account == 1:
            self.reply(502, {'error': {'message': '合成提交状态未知'}}, {})
            return
        if account == 1 and label.startswith(('quota-', 'fork-quota-', 'receipt-quota-',
                                               'exhausted-', 'restricted-', 'unconfirmed-', 'local-')):
            window = '7d' if label.startswith('quota-7d-') else '5h'
            reset = int(time.time()) + (3600 if window == '5h' else 5 * 86400)
            with self.lock:
                record['reset'] = reset
            headers.update({
                'x-v3-tui-error-source': 'local_provider_http' if label.startswith('local-') else 'managed_oauth_http',
                f'anthropic-ratelimit-unified-{window}-status': 'allowed_warning' if label.startswith('unconfirmed-') else 'rejected',
                f'anthropic-ratelimit-unified-{window}-utilization': '1',
                f'anthropic-ratelimit-unified-{window}-reset': str(reset),
            })
            self.reply(429, {'type': 'error', 'error': {'type': 'rate_limit_error',
                                                       'message': '合成模型 429'}}, headers)
            return
        self.reply(200, {'id': 'msg_synthetic_tui', 'type': 'message', 'role': 'assistant',
                         'model': body['model'], 'content': [{'type': 'text', 'text': '合成成功'}],
                         'stop_reason': 'end_turn', 'usage': {'input_tokens': 2, 'output_tokens': 1}}, headers)


def main():
    """只在独立子进程设置回环传输环境并执行对应Rust测试。@return 测试退出码。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--v2', action='store_true', help='验证正式 V2 额度切换与停接')
    v2 = parser.parse_args().v2
    server = ThreadingHTTPServer(('127.0.0.1', 0), TuiQuotaHandler if v2 else RateLimitHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {**os.environ, 'V3_RUNTIME_URL': f'http://127.0.0.1:{server.server_port}',
           'V3_INTERNAL_TOKEN': 'synthetic-control-token' * 2, 'V3_DEPLOYMENT_ID': 'native-repair-fixture',
           'V3_RELEASE': 'native-repair-fixture', 'V3_UPDATE_GATE_DIR': '',
           'FLOWER_RATE_LIMIT_FIXTURE': 'v2' if v2 else '1'}
    try:
        test = 'tui_quota_and_account_failover' if v2 else 'native_rate_limit_gateway_roundtrip'
        return subprocess.run(['cargo', 'test', '--locked', '--lib', test,
                               '--', '--ignored', '--nocapture'],
                              cwd=Path(__file__).resolve().parents[1], env=env).returncode
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    raise SystemExit(main())
