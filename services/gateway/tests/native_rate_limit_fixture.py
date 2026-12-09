"""以回环私有 sender 验证 native 的429分类、换号及原请求截止。"""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import ThreadingHTTPServer

from native_signature_fixture import Handler


def write_admission(directory, blocked):
    """原子发布隔离维护状态。@param directory 夹具目录。@param blocked 是否暂停。@return None。"""
    record = {'schema_version': 1, 'deployment': 'native-repair-fixture',
              'phase': 'blocked' if blocked else 'idle', 'target_release': None,
              'operation_id': str(uuid.uuid4()) if blocked else None,
              'epoch': str(uuid.uuid4()), 'revision': str(uuid.uuid4()), 'created_at': '2026-11-30T00:00:00Z'}
    with tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False) as record_file:
        json.dump(record, record_file)
    os.replace(record_file.name, Path(directory) / 'admission.json')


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
    binding_updates = {}
    offline_senders = set()
    receipt_started = {}
    receipt_release = {}
    receipt_prepares = []
    lock = threading.Lock()

    def endpoint(self, environment, revision):
        """生成回环节点的分配地址。@param environment 环境身份。@param revision 分配修订。@return 中继地址。"""
        deployment = hashlib.sha256(b'native-repair-fixture').hexdigest()[:12]
        return (f'http://127.0.0.1:{self.server.server_port}/cluster-transports/v2/'
                f'{deployment}/{"b" * 32}/{environment}/{revision}')

    def do_GET(self):
        """按账号返回各自独立的正式路径和 V2 能力。@return None。"""
        if self.path.startswith('/receipt-started/'):
            label = self.path.rsplit('/', 1)[1]
            with self.lock:
                started = self.receipt_started.setdefault(label, threading.Event())
            self.reply(200 if started.wait(15) else 504, {})
        elif self.path == '/receipt-prepares':
            with self.lock:
                prepared = list(self.receipt_prepares)
            self.reply(200, prepared)
        elif self.path.startswith('/internal/v3/transport/'):
            account = int(self.path.rsplit('/', 1)[1].split('?')[0])
            environment = f'{account:032x}'
            with self.lock:
                update = self.binding_updates.get(account)
            binding = {'account_id': account, 'environment_id': environment, 'generation': 1,
                       'endpoint': self.endpoint(environment, 1), 'secret': 'synthetic-private-secret' * 2,
                       'release_id': 'native-repair-fixture'}
            if update is not None:
                if update['confirmed']:
                    install = update.get('system_install', False)
                    binding['tui_predecessors'] = [{key: binding[key] for key in (
                        'account_id', 'environment_id', 'endpoint', 'release_id')}
                        | {'generation': 1 if install else 2, 'system_install': install}]
                binding.update(generation=3, endpoint=self.endpoint(environment, 2))
            self.reply(200, binding)
        elif self.path.endswith('/internal/status'):
            environment, revision = self.path.split('/')[-4:-2]
            with self.lock:
                offline = int(environment, 16) in self.offline_senders
            if offline:
                self.reply(503, {})
                return
            self.reply(200, {'environment_id': environment, 'generation': 1 if revision == '1' else 3, 'active': 0,
                'tui_v2': {'account_id': int(environment, 16), 'release_id': 'native-repair-fixture',
                           'protocol': 1, 'ready': True, 'idle': True, 'event_source': 'local_unix',
                           'direct_https_protocol': 1, 'client_system_prompt_policy_protocol': 1}})
        elif self.path.endswith('/internal/native/status'):
            environment = self.path.split('/')[-5]
            self.reply(200, {'raw_input_protocol': 1, 'environment_id': environment,
                            'generation': 1, 'versions': {'2.1.293': {'available': True}}})
        else:
            super().do_GET()

    def do_POST(self):
        """记录实际模型提交并提供可信或本地的拒绝响应。@return None。"""
        if self.path == '/admission':
            update = json.loads(self.rfile.read(int(self.headers['content-length'])))
            write_admission(self.server.gate, update['blocked'])
            self.reply(200, {})
            return
        if self.path.startswith('/binding-update/'):
            account = int(self.path.rsplit('/', 1)[1])
            update = json.loads(self.rfile.read(int(self.headers['content-length'])))
            with self.lock:
                self.binding_updates[account] = update
            self.reply(200, {})
            return
        if self.path.startswith('/sender-offline/'):
            account = int(self.path.rsplit('/', 1)[1])
            update = json.loads(self.rfile.read(int(self.headers['content-length'])))
            with self.lock:
                if update['offline']:
                    self.offline_senders.add(account)
                else:
                    self.offline_senders.discard(account)
            self.reply(200, {})
            return
        if self.path.startswith('/receipt-release/'):
            with self.lock:
                self.receipt_release[self.path.rsplit('/', 1)[1]].set()
            self.reply(200, {})
            return
        if '/internal/tui-v2/' not in self.path:
            return super().do_POST()
        action = self.path.rsplit('/', 1)[1]
        identity = json.loads(base64.b64decode(self.headers['x-v3-tui-reservation']))
        reservation = identity['reservation_id']
        account = identity['account_id']
        if action == 'prepare':
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            label = body['messages'][0]['content']
            if label.startswith('receipt-install-'):
                original = identity['continuation_only']
                with self.lock:
                    self.receipt_prepares.append({'label': label, 'continuation_only': original,
                                                 'receipt_generation': identity.get('receipt_generation'),
                                                 'session_id': identity['session_id'], 'reservation': reservation})
                if original:
                    detail = ('install_interrupted_receipt' if label.startswith('receipt-install-accepted-')
                              else 'interrupted_receipt')
                    self.reply(409, {}, {'x-v3-tui-prepare-reason': 'tool_history_changed',
                                         'x-v3-tui-prepare-detail': detail})
                    return
            if label.startswith('receipt-native-'):
                original = identity['continuation_only']
                if label.startswith(('receipt-native-legacy-', 'receipt-native-metadata-', 'receipt-native-spoofed-')):
                    assert 'x-v3-tui-input-format' not in self.headers
                with self.lock:
                    self.receipt_prepares.append({'label': label, 'continuation_only': original,
                                                 'reservation': reservation})
                if original:
                    detail = ('synthetic-unknown-detail' if label.startswith('receipt-native-spoofed-')
                              else 'actor_missing')
                    self.reply(409, {}, {'x-v3-tui-prepare-reason': 'tool_history_changed',
                                         'x-v3-tui-prepare-detail': detail})
                    return
            if label.startswith('prepare-limited-'):
                self.reply(429, {})
                return
            if identity['continuation_only'] and label.startswith(('receipt-pool-protocol-',
                                                                  'receipt-prepare-unavailable-')):
                stage = ('tui_prepare_pool_protocol' if label.startswith('receipt-pool-protocol-')
                         else 'tui_prepare_exchange')
                self.reply(503, {}, {'x-v3-tui-error-source': stage})
                return
            active_original = (label.startswith('receipt-race-active-')
                               and body['messages'][-1]['content'][0]['content'] == '原结果')
            if label.startswith('fork-workspace-missing-') and identity['continuation_only']:
                self.reply(400, {}, {'x-v3-tui-prepare-reason': 'unrecoverable_tool'})
                return
            if label.startswith('fork-exited-') and identity['continuation_only']:
                self.reply(422, {})
                return
            if (label.startswith(('receipt-race-occupied-', 'receipt-race-active-', 'fork-'))
                    and identity['continuation_only'] and not active_original):
                detail = ('distinct_receipt' if label.startswith('receipt-race-active-')
                          else 'receipt_plan_mismatch' if label.startswith('fork-draining-')
                          else 'actor_missing' if label.startswith('receipt-race-occupied-')
                          else 'receipt_mismatch')
                self.reply(409, {}, {'x-v3-tui-prepare-reason': 'tool_history_changed',
                                     'x-v3-tui-prepare-detail': detail})
                return
            handoff = ('continuation' if identity['continuation_only']
                       and (active_original or label.startswith(('receipt-quota-', 'receipt-closed-')))
                       else 'new')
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
            if label.startswith(('receipt-race-', 'receipt-install-')):
                record.update(session_id=identity['session_id'], continuation_only=identity['continuation_only'],
                              last_content=body['messages'][-1]['content'])
            self.records.append(record)
            release = None
            if (label.startswith('receipt-race-active-') and handoff == 'continuation'
                    or label.startswith(('receipt-native-', 'receipt-install-'))):
                release = self.receipt_release.setdefault(label, threading.Event())
                self.receipt_started.setdefault(label, threading.Event()).set()
        if release is not None and not release.wait(15):
            self.reply(504, {})
            return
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
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--v2', action='store_true', help='验证正式 V2 额度切换与停接')
    modes.add_argument('--v2-binding', action='store_true', help='验证 V2 换版后后台承接')
    modes.add_argument('--v2-receipt-race', action='store_true', help='验证 V2 并发工具回执续接')
    modes.add_argument('--v2-install-interrupted', action='store_true', help='验证已开始工具的原会话换代接续')
    args = parser.parse_args()
    v2 = args.v2 or args.v2_binding or args.v2_receipt_race or args.v2_install_interrupted
    server = ThreadingHTTPServer(('127.0.0.1', 0), TuiQuotaHandler if v2 else RateLimitHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {**os.environ, 'V3_RUNTIME_URL': f'http://127.0.0.1:{server.server_port}',
           'V3_INTERNAL_TOKEN': 'synthetic-control-token' * 2, 'V3_DEPLOYMENT_ID': 'native-repair-fixture',
           'V3_RELEASE': 'native-repair-fixture', 'V3_UPDATE_GATE_DIR': '',
           'FLOWER_RATE_LIMIT_FIXTURE': 'v2' if v2 else '1'}
    try:
        test = 'tui_quota_and_account_failover' if v2 else 'native_rate_limit_gateway_roundtrip'
        if args.v2_binding:
            test = 'tui_binding_advances_before_model_requests'
        if args.v2_receipt_race:
            test = 'tui_completed_receipt_'
        if args.v2_install_interrupted:
            test = 'tui_interrupted_receipt_after_account_install'
        with tempfile.TemporaryDirectory(prefix='v2-binding-gate-') as directory:
            if args.v2_binding or args.v2_install_interrupted:
                server.gate = directory
                write_admission(directory, False)
                env.update(V3_UPDATE_GATE_DIR=directory, V3_ACCOUNT_RELEASE=env['V3_RELEASE'])
            return subprocess.run(['cargo', 'test', '--locked', '--lib', test,
                                   '--', '--ignored', '--nocapture'],
                                  cwd=Path(__file__).resolve().parents[1], env=env).returncode
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    raise SystemExit(main())
