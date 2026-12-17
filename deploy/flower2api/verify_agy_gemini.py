"""在断网容器使用真实网关HTTP和SQLite验证Gemini接入，原生发送边界使用合成替身。"""
import argparse
import base64
import copy
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ENVIRONMENT='a'*32
SECRET='synthetic-internal-proof-at-least-32-bytes'
SENDER_HOSTS = {env: 'flower2api-' + hashlib.sha256(b'synthetic').hexdigest()[:12] + '-' + env
                for env in (ENVIRONMENT, 'b' * 32)}
TUI_IDENTITY = {'backend':'agy_tui', 'protocol_version':2, 'adapter_revision':'a' * 64,
                'source_sha256':'f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48'}


def require(condition, message):
    """保持优化模式下的测试断言。@param condition 实际条件。@param message 固定失败说明。@return 无。"""
    if not condition:raise ValueError(message)


class Fixture(BaseHTTPRequestHandler):
    """提供内部环境绑定和可阻塞的原生工具轮事件。"""
    calls=[]
    messages_history_attempts=set()
    waiting=threading.Event()
    tool_finished=threading.Event()
    tool_drained=threading.Event()
    tool_completions=[]
    refreshes=0
    cancelled=threading.Event()
    stopped_tool=threading.Event()
    policy_failed=False
    reminder_failed=False
    extension_binding = False
    extension_failed = False
    recovery_scope = None
    verified_environments = set()
    binding_gate = None
    binding_prepared = threading.Event()
    binding_candidates = []
    submission_times = {}
    quota_observations = {}
    quota_checks = []

    def log_message(self,*args):
        """避免把查询密钥和私有正文打印到测试日志。@param args HTTP日志参数。@return 无。"""

    def do_GET(self):
        """返回合成运行绑定或对应账号发送器的私有状态。@return 无。"""
        path = self.path.partition('?')[0]
        if path == '/internal/status':
            # 独立历史在认领发送权前会重新查询选定的发送器，不能用编排器的绑定代替。
            require((Fixture.recovery_scope or Fixture.extension_binding) and self.headers.get('Authorization') == 'Bearer ' + SECRET,
                    '核对 V2 发送器状态的调用来源错误')
            environment = next((env for env, host in SENDER_HOSTS.items()
                                if self.headers.get('Host') == host + ':8091'), None)
            require(environment is not None, '发送器状态目标与合成环境不符')
            Fixture.verified_environments.add(environment)
            value = {'environment_id':environment, 'generation':1, 'active':0,
                     'agy':{'state':'unprepared', 'selected_backend':'agy_tui', 'capacity_protocol':1,
                            'workers':0, 'allocated_workers':0, 'active':0, 'idle_workers':0, 'max_workers':1}}
            self.send_response(200)
            self.send_header('content-type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())
            return
        require(path in ['/internal/v3/transport/1','/internal/v3/transport/2'],'请求偏离合成运行时')
        account=int(path.rsplit('/',1)[1]);environment=ENVIRONMENT if account==1 else 'b'*32
        gate = Fixture.binding_gate
        if gate is not None:
            Fixture.binding_candidates.append(account)
            Fixture.binding_prepared.set()
            gate.wait(timeout=5)
            Fixture.binding_gate = None
        host = SENDER_HOSTS[environment]
        value={'account_id':account,'environment_id':environment,'generation':1,'endpoint':f'http://{host}:8091',
            'secret':SECRET,'release_id':'synthetic-release'}
        if Fixture.recovery_scope or Fixture.extension_binding:
            value['agy_request_backend'] = 'agy_tui'
        self.send_response(200);self.send_header('content-type','application/json');self.end_headers()
        self.wfile.write(json.dumps(value).encode())

    def do_POST(self):
        """按真实私有信封输出源帧、HTTP终态和物理收口。@return 无。"""
        if self.path.partition('?')[0] in ('/internal/v3/agy-environments/1', '/internal/v3/agy-environments/2'):
            require(self.headers.get('Authorization') == 'Bearer ' + SECRET, '环境登记证明错误')
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path=='/internal/v3/agy-auth/refresh':
            require(self.headers.get('Authorization')=='Bearer '+SECRET,'管理证明错误')
            value=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            document=value['document'];document['token']['access_token']='synthetic-refreshed-'+str(value['generation'])
            document['token']['expiry']='2099-01-01T00:00:00Z'
            Fixture.refreshes+=1
            self.send_response(200);self.send_header('content-type','application/json');self.end_headers()
            self.wfile.write(json.dumps({'email_address':'synthetic@example.test','document':document}).encode());return
        if self.path == '/internal/v3/agy-auth/verify':
            require(self.headers.get('Authorization') == 'Bearer ' + SECRET, '额度查询证明错误')
            value = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            email = value['document']['id_token_email']
            Fixture.quota_checks.append(email)
            observation = Fixture.quota_observations.get(email)
            if observation is None:
                self.send_response(503)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header('content-type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'email_address':email, **observation}).encode())
            return
        if self.path=='/internal/agy/cancel':
            require(self.headers.get('Authorization')=='Bearer '+SECRET,'取消证明错误')
            value=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            source=next((item for item in Fixture.calls if item['request']['request_id']==value['request_id']
                         and item['api_token_id']==value['api_token_id']),None)
            require(source is not None,'取消缺少原尝试')
            if source['body']['contents'][0]['parts'][0].get('text') in ('cancel-stream', 'usage-ledger-cancel'):
                Fixture.cancelled.set()
            if source['body']['contents'][0]['parts'][0].get('text') == 'visible-stop-tool':
                Fixture.stopped_tool.set()
            self.send_response(204);self.end_headers();return
        if self.path=='/internal/agy/tools':
            require(self.headers.get('Authorization')=='Bearer '+SECRET,'内部证明错误')
            value=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            require('credential_snapshot' not in value,'工具收口意外发布凭据')
            require(any(item['request']['request_id']==value['previous_request_id'] and item['api_token_id']==value['api_token_id'] for item in Fixture.calls),'工具控制归属错误')
            Fixture.tool_completions.append(value['previous_request_id'])
            Fixture.tool_finished.set();require(Fixture.tool_drained.wait(5),'原工具物理收口失败')
            self.send_response(200);self.send_header('content-type','application/json');self.end_headers()
            self.wfile.write(json.dumps({'finished':True,'request_id':value['request']['request_id'],'previous_request_id':value['previous_request_id']}).encode())
            return
        require(self.path in ('/internal/agy/generate', '/internal/agy/search'), '请求偏离合成发送器')
        require(self.headers.get('Authorization')=='Bearer '+SECRET,'内部证明错误')
        value=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        require('refresh_token' not in value['credential_snapshot'],'业务副本包含RT')
        account=value['request']['account_id'];environment=ENVIRONMENT if account==1 else 'b'*32
        require(account in [1,2] and value['request']['environment_id']==environment,'私有归属错误')
        Fixture.submission_times[value['request']['request_id']] = time.monotonic()
        Fixture.calls.append(copy.deepcopy(value))
        if self.headers.get('x-v3-agy-messages-history') == '1':
            Fixture.messages_history_attempts.add(value['request']['request_id'])
        request=value['request']['request_id']
        identity = TUI_IDENTITY if Fixture.recovery_scope or Fixture.extension_binding else {}
        def emit(kind,**fields):
            event={'protocol':'agy-account-supervisor','schema_version':1,'type':kind,'request_id':request,
                'account_id':account,'environment_id':environment,'environment_generation':1,**identity,**fields}
            self.wfile.write((json.dumps(event)+'\n').encode());self.wfile.flush()
        if self.path == '/internal/agy/search':
            self.send_response(200)
            self.send_header('content-type', 'application/x-ndjson')
            self.end_headers()
            emit('search_result', result={'sources':[{'url':'https://example.test/fixture','title':'合成来源'}], 'usage':{}})
            emit('job_finalized', status='completed')
            return
        def native(kind,**fields):
            if recovery_case and identity and tools:
                # 让扩展用例从真实的 V2 工具身份进入回填，保留网关生成的原始输入证明。
                fields.update(native_cascade_id='a9ce4095-2677-4651-9216-663bb0291cd5',
                              worker_id='4ddec0b3-d36b-41d7-9768-2c2d0aa8f4a9')
                if fields.get('native_tool_pending'):
                    fields['native_tui_tool_wait'] = True
            emit('native_event',credential_generation=value['credential_snapshot']['credential_generation'],
                event={'type':kind,'request_id':request,'generation':'synthetic-worker',**fields})
        body=value['body'];contents=body['contents']
        # 夹具里的真实续轮仅包含回填，带独立新问题的历史资料按普通生成应答。
        results=bool(contents[-1]['parts']) and all('functionResponse' in part for part in contents[-1]['parts'])
        tools=body.get('tools') and not results
        mode=contents[0]['parts'][0].get('text','')
        if mode == 'usage-ledger-connection-error':
            self.close_connection = True
            return
        self.send_response(200);self.send_header('content-type','application/x-ndjson');self.end_headers()
        recovery_case = mode.startswith('tui-session-recovery-')
        policy=value.get('system_prompt_policy',{'schema_version':1,'enabled':False,'rule_version':'new-api-homoglyph-v1'})
        prompt_source = 'cortex_user_reminder' if 'user_reminder_index' in policy else 'cortex_custom_system'
        report={**policy,'source':prompt_source,'rule_sha256':'c'*64,'changed':False,
            'replaced_codepoints':0,'system_codepoints':len('\n'.join(part.get('text','') for part in body.get('systemInstruction',{}).get('parts',[])))}
        report.pop('user_reminder_index', None)
        if mode == 'extension-auth-recover':
            require(self.headers.get('x-v3-agy-native-defaults') == '1'
                    and self.headers.get('x-v3-agy-client-extension-offset') == '1'
                    and 'systemInstruction' not in body, '扩展重试的系统词来源或私有位置异常')
            report.update(source='cortex_native_default', client_extension_checkpoint=True)
        if mode=='policy-wrong-receipt':report['rule_version']='unknown'
        native('request_accepted',parameter_policy=[{'field':'generationConfig.temperature','policy':'native_default'}],
            **({} if mode=='policy-no-receipt' else {'system_prompt_policy':report}))
        if mode in ('usage-ledger-complete', 'usage-ledger-eof', 'usage-ledger-cancel'):
            first = {
                'candidates': [{'content': {'role': 'model', 'parts': [{'text': '合成首帧'}]}}],
                'usageMetadata': {
                    'promptTokenCount': 100, 'cachedContentTokenCount': 40,
                    'candidatesTokenCount': 11, 'thoughtsTokenCount': 3, 'totalTokenCount': 114,
                },
            }
            native('gemini_response', data={'data_base64': base64.b64encode(json.dumps(first).encode()).decode()})
            if mode == 'usage-ledger-eof':
                return
            if mode == 'usage-ledger-cancel':
                require(Fixture.cancelled.wait(5), '带用量的流未收到原作业取消')
                emit('job_finalized', status='cancelled')
                return
            final = {
                'candidates': [{'index': 0, 'finishReason': 'STOP'}],
                'usageMetadata': {
                    'promptTokenCount': 90, 'cachedContentTokenCount': 30,
                    'candidatesTokenCount': 20, 'thoughtsTokenCount': 7, 'totalTokenCount': 117,
                },
            }
            native('gemini_response', data={'data_base64': base64.b64encode(json.dumps(final).encode()).decode()})
            native('completed', native_tool_pending=False, native_model_calls=1)
            emit('job_finalized', status='completed')
            return
        if recovery_case:
            if results:
                emit('rejected', **TUI_IDENTITY, code='agy_tui_session_uncertain')
                return
            if Fixture.recovery_scope:
                require(environment in Fixture.verified_environments and value['request']['generation'] == 1,
                        '独立追问未核对同一代发送器的实际后端')
                # 原作业未决时另开工作区。独立历史与原热轮的回填证明和续接标记互斥。
                session = self.headers.get('x-v3-agy-tui-session')
                require(session and hashlib.sha256(json.dumps(session).encode()).hexdigest() == Fixture.recovery_scope
                        and self.headers.get('x-v3-agy-messages-history') == '1',
                        '独立历史缺少原会话身份或 Messages 来源')
                require(value.get('tui_history_fork') is True and not value.get('tui_tool_followup')
                        and 'x-v3-agy-tui-tool-history-verified' not in self.headers
                        and 'x-v3-agy-tui-previous-attempt' not in self.headers
                        and 'x-v3-agy-tui-previous-revision' not in self.headers,
                        '未决工具追问混用了独立历史与热续轮身份')
                parts = [part for row in contents[2:] for part in row['parts']]
                receipts = [part['functionResponse'] for part in parts if 'functionResponse' in part]
                require([(receipt['id'], receipt['response']['result']) for receipt in receipts]
                        == [(f'{mode}-read-0', '合成甲'), (f'{mode}-read-1', '合成乙')]
                        and parts[-1] == {'text':'继续'},
                        '新轮收到的工具结果或用户输入变化')
                tools = False
        if mode in ['policy-no-receipt','policy-wrong-receipt']:
            emit('job_finalized',status='error');return
        if mode.startswith(('provider-gemini-', 'provider-messages-')):
            if mode.endswith('after'):
                first = {'candidates':[{'content':{'role':'model','parts':[{'text':'公开首段'}]}}]}
                native('gemini_response', data={'data_base64':base64.b64encode(json.dumps(first).encode()).decode()})
            error = {'code':400, 'status':'INVALID_ARGUMENT', 'message':'fixture-private',
                'details':[{'@type':'type.googleapis.com/google.rpc.BadRequest',
                            'fieldViolations':[{'field':'generationConfig.responseSchema','description':'fixture-private'}]}]}
            if mode.endswith('terminal'):
                native('error', code='agy_tui_provider_invalid_argument', upstream_error=error)
            else:
                native('gemini_response', data={'data_base64':base64.b64encode(json.dumps({'error':error}).encode()).decode()})
            emit('job_finalized', status='error')
            return
        control_cases = {'control-400': 400, 'control-502': 502, 'control-200': 200,
            'control-legacy': None, 'control-after-frame': 400}
        if results and mode.startswith('replay-control-'):
            mode = mode.removeprefix('replay-')
        if mode in control_cases:
            after_frame = mode == 'control-after-frame'
            if after_frame:
                frame = {'candidates': [{'content': {'role': 'model', 'parts': [{'text': '合成首帧'}]}}]}
                native('gemini_response', data={'data_base64': base64.b64encode(json.dumps(frame).encode()).decode()})
            status = control_cases[mode]
            http_status = {} if status is None else {'control_http_status': status}
            native('error', code='native_request_failed', native_model_calls=int(after_frame), **http_status)
            emit('job_finalized', status='error')
            return
        policy_auth=mode=='policy-auth-recover' and not Fixture.policy_failed
        if policy_auth:
            Fixture.policy_failed=True
            with sqlite3.connect('/state/gateway.sqlite') as database:
                database.execute('UPDATE accounts SET agy_system_prompt_homoglyph_enabled=0 WHERE id=1')
        reminder_auth = mode == 'reminder-auth-recover' and not Fixture.reminder_failed
        if reminder_auth:
            Fixture.reminder_failed = True
            with sqlite3.connect('/state/gateway.sqlite') as database:
                database.execute('UPDATE accounts SET agy_system_prompt_as_user_reminder=0 WHERE id=1')
        extension_auth = mode == 'extension-auth-recover' and not Fixture.extension_failed
        if extension_auth:
            Fixture.extension_failed = True
            with sqlite3.connect('/state/gateway.sqlite') as database:
                database.execute('UPDATE accounts SET agy_v2_preserve_client_context=0 WHERE id=1')
        if mode in ('visible-stop', 'visible-stop-tool'):
            for text in ('原文结', '束隐藏'):
                frame = {'candidates':[{'index':0,'content':{'role':'model','parts':[{'text':text}]}}]}
                native('gemini_response',data={'data_base64':base64.b64encode(json.dumps(frame).encode()).decode()})
            frame = {'candidates':[{'index':0,'finishReason':'STOP'}],
                     'usageMetadata':{'promptTokenCount':5,'candidatesTokenCount':6,'totalTokenCount':11}}
            native('gemini_response', data={'data_base64':base64.b64encode(json.dumps(frame).encode()).decode()})
            if mode == 'visible-stop-tool':
                call = {'functionCall':{'id':'late','name':'lookup','args':{}}}
                frame = {'candidates':[{'content':{'role':'model','parts':[call]}}]}
                native('gemini_response', data={'data_base64':base64.b64encode(json.dumps(frame).encode()).decode()})
                native('completed',native_tool_pending=True)
                require(Fixture.stopped_tool.wait(10), '停止后的工具等待未取消')
                emit('job_finalized',status='cancelled')
                return
            native('completed',native_tool_pending=False)
            emit('job_finalized',status='completed')
            return
        if mode=='cancel-stream':
            frame={'candidates':[{'content':{'role':'model','parts':[{'text':'合成首帧'}]}}]}
            native('gemini_response',data={'data_base64':base64.b64encode(json.dumps(frame).encode()).decode()})
            try:
                for _ in range(200):
                    native('stream_event',data={'event':'synthetic_keepalive'})
                    if Fixture.cancelled.wait(.05):
                        emit('job_finalized',status='cancelled')
                        break
            except OSError:
                Fixture.cancelled.set()
            return
        auth_error=policy_auth or reminder_auth or extension_auth or mode=='auth-always' or mode=='auth-recover' and value['credential_snapshot']['credential_generation']==2 or mode=='auth-after-frame'
        if auth_error or mode=='capacity-error':
            if mode=='auth-after-frame':
                frame={'candidates':[{'content':{'role':'model','parts':[{'text':'已经交付的合成片段'}]}}]}
                native('gemini_response',data={'data_base64':base64.b64encode(json.dumps(frame).encode()).decode()})
            frame={'error':{'code':401 if auth_error else 429,'status':'UNAUTHENTICATED' if auth_error else 'RESOURCE_EXHAUSTED'}}
            native('gemini_response',data={'data_base64':base64.b64encode(json.dumps(frame).encode()).decode()})
            native('error',code='native_stream_incomplete',native_model_calls=1)
            emit('job_finalized',status='error');return
        part={'functionCall':{'id':'synthetic-call','name':'synthetic_tool','args':{'x':1}},'thoughtSignature':'synthetic-signature'} if tools else {'text':'合成回复'}
        parts = ([{'functionCall':{'id':f'{mode}-read-{i}','name':'Read','args':{'file_path':f'{i}.txt'}}}
                  for i in range(2)] if recovery_case and tools else [part])
        frame={'candidates':[{'content':{'role':'model','parts':parts},'finishReason':'STOP'}],'usageMetadata':{'totalTokenCount':7}}
        native('gemini_response',data={'data_base64':base64.b64encode(json.dumps(frame).encode()).decode()})
        native('completed',native_tool_pending=bool(tools),native_model_calls=1)
        if tools:
            Fixture.waiting.set()
            require(Fixture.tool_finished.wait(45),'原工具轮未完成')
        elif results:
            require(value['credential_snapshot']['credential_generation']==2,'续轮没有采用新代AT')
            Fixture.tool_finished.set()
        emit('job_finalized',status='completed')
        if tools:Fixture.tool_drained.set()


def verify_session_affinity(database, request, base, body):
    """验证双账号真实发送与持久会话一致。@param database 隔离 SQLite。@param request HTTP 夹具。@param base 生成入口。@param body 请求模板。@return 无。"""
    def send(payload, key='synthetic-both-key', session_id=None, streaming=False):
        request_ids = []
        action = 'streamGenerateContent?alt=sse' if streaming else 'generateContent'
        status, _ = request(base + action, payload, key=key, session_id=session_id, request_ids=request_ids)
        require(status == 200, '会话测试请求失败：' + str(status))
        until = time.monotonic() + 5
        while time.monotonic() < until:
            row = database.execute('SELECT summary_json FROM request_diagnostics WHERE request_id=? AND finished_at IS NOT NULL', (request_ids[0],)).fetchone()
            if row:
                return json.loads(row[0])
            time.sleep(.02)
        raise ValueError('会话测试请求缺少持久诊断')

    with database:
        database.execute('UPDATE accounts SET priority=id')
    opening = copy.deepcopy(body)
    opening['contents'][0]['parts'][0]['text'] = '合成粘性会话开场'
    continued = copy.deepcopy(opening)
    continued['contents'].extend([{'role':'model','parts':[{'text':'合成回复'}]},
        {'role':'user','parts':[{'text':'合成粘性会话下一轮'}]}])
    first = send(opening)
    key = first.get('derived_session_id')
    require(first['account_id'] == 1 and key and len(key) == 64 and 'original_session_id' not in first,
        '首轮没有记录派生会话或没有提交到优先账号')
    with database:
        database.execute('UPDATE accounts SET priority=0 WHERE id=2')
    next_turn = send(continued, streaming=True)
    require(next_turn['account_id'] == 1 and next_turn.get('derived_session_id') == key,
        '切换流式或账号优先级后有效粘性失效')
    other = send(opening, key='synthetic-two-key')
    require(other['account_id'] == 2 and other.get('derived_session_id') != key, '不同 API Token 共用派生键')

    require(request('/admin/accounts/1/work-control', {'api_accepting':False}, admin=True, method='PUT')[0] == 200,
        '合成账号暂停接单失败')
    try:
        before = len(Fixture.calls)
        switched = send(continued)
        require(switched['account_id'] == 2 and switched.get('derived_session_id') == key
                and len(Fixture.calls) == before + 1 and Fixture.calls[-1]['request']['account_id'] == 2,
                '原账号暂停后应在可用账号单次派发')
        require(database.execute('SELECT account_id FROM gateway_session_bindings WHERE session_key=?', (key,)).fetchone() == (2,),
                '切换账号后会话绑定未保存')
    finally:
        require(request('/admin/accounts/1/work-control', {'api_accepting':True}, admin=True, method='PUT')[0] == 200,
            '合成账号恢复接单失败')
    with database:
        database.execute('UPDATE accounts SET priority=id')
    retained = send(continued)
    require(retained['account_id'] == 2 and retained.get('derived_session_id') == key,
            '原账号恢复接单后未保留有效期内的新绑定')
    with database:
        database.execute('UPDATE gateway_session_bindings SET expires_at_ms=0 WHERE session_key=?', (key,))
    expired = send(continued)
    require(expired['account_id'] == 1 and expired.get('derived_session_id') == key
            and database.execute('SELECT account_id FROM gateway_session_bindings WHERE session_key=?', (key,)).fetchone() == (1,),
            '会话过期后未按优先级重新绑定')

    with database:
        database.execute('UPDATE accounts SET priority=0 WHERE id=2')
    explicit = 'synthetic-agy-session-header'
    explicit_first = send(opening, session_id=explicit)
    with database:
        database.execute('UPDATE accounts SET priority=0 WHERE id=1')
        database.execute('UPDATE accounts SET priority=1 WHERE id=2')
    explicit_next = send(continued, session_id=explicit)
    for root in (explicit_first, explicit_next):
        require(root['account_id'] == 2 and root.get('original_session_id') == explicit and 'derived_session_id' not in root,
            '显式会话头的优先级、显示或账号归属错误')

    with database:
        database.execute('UPDATE accounts SET priority=0')
    simultaneous = copy.deepcopy(opening)
    simultaneous['contents'][0]['parts'][0]['text'] = '合成并发首轮'
    Fixture.binding_candidates.clear()
    Fixture.binding_prepared.clear()
    Fixture.binding_gate = threading.Barrier(2)
    before = len(Fixture.calls)
    with ThreadPoolExecutor(max_workers=2) as workers:
        one = workers.submit(request, base+'generateContent', simultaneous, key='synthetic-both-key')
        require(Fixture.binding_prepared.wait(5), '并发首轮没有进入发送准备')
        two = workers.submit(request, base+'generateContent', simultaneous, key='synthetic-both-key')
        require(all(call.result()[0] == 200 for call in (one, two)), '绑定竞争后请求未恢复')
    require(set(Fixture.binding_candidates) == {1, 2}, '并发测试需要两个不同的初选账号')
    sent = Fixture.calls[before:]
    require(len(sent) == 2 and len({call['request']['account_id'] for call in sent}) == 1, '并发首轮提交到了多个账号')


def open_uncertain_tool(database, request, session, mode):
    """构造同一会话中连续两项 Read 和送达待核对的回填。@param database 隔离库。@param request 网关入口。
    @param session 公开会话。@param mode 夹具场景。@return 回填正文与原批次回执。
    """
    opening = {'model':'gemini-synthetic','stream':False,
               'messages':[{'role':'user','content':mode}],
               'tools':[{'name':'Read','input_schema':{'type':'object'}}]}
    Fixture.tool_finished.clear()
    Fixture.tool_drained.clear()
    before, before_tools = len(Fixture.calls), len(Fixture.tool_completions)
    roots = []
    status, raw = request('/v1/messages', opening, session_id=session, request_ids=roots)
    require(status == 200, '合成原轮缺少已完成的 Read 调用')
    source = roots[0]
    calls = json.loads(raw)['content']
    require([call['name'] for call in calls] == ['Read', 'Read'], '初始工具组投影错误')
    backfill = {**opening,'messages':[
        *opening['messages'], {'role':'assistant','content':calls},
        {'role':'user','content':[{'type':'tool_result','tool_use_id':call['id'],'content':text}
                                  for call, text in zip(calls, ('合成甲','合成乙'), strict=True)]}]}
    status, raw = request('/v1/messages', backfill, session_id=session)
    require(status == 409 and json.loads(raw)['error']['code'] == 'AGY_TUI_SESSION_UNCERTAIN',
            '原轮没有交付提交状态未知的 409')
    prior = database.execute('SELECT batch_key,session_scope,attempt_id,body_key FROM agy_tool_receipts WHERE source_id=?',
                             (source,)).fetchone()
    require(prior and prior[1] and prior[2] and prior[3], '合成原轮缺少会话或持久回填正文')
    require(len(Fixture.calls) == before + 2 and len(Fixture.tool_completions) == before_tools + 1,
            '原始工具组应只回填一次并发起一次接续')
    return backfill, prior


def verify_extension_replays(database, request):
    """按实际出站内容验证工具后的独立重读。@param database 隔离数据库。@param request 真实 HTTP 入口。@return 无。"""
    def choose(keep):
        with database:
            database.execute('UPDATE accounts SET agy_v2_preserve_client_context=1,agy_keep_token_budget=? WHERE id=1',
                             (int(keep),))

    def verify_sends(payload, session, expected):
        """核对公开终态及实际生成次数。@param payload 合成历史。@param session 会话。@param expected 预期次数。@return 无。"""
        before = len(Fixture.calls)
        status, raw = request('/v1/messages', payload, session_id=session)
        reply = json.loads(raw)
        require(status == 200 and reply['stop_reason'] == 'end_turn' and len(Fixture.calls) == before + expected,
                f'{session} 返回或实际派发次数错误，HTTP {status}，预期 {expected}，实际 {len(Fixture.calls)-before}，'
                f'{reply.get("error", {}).get("message", "") if isinstance(reply.get("error"),dict) else ""}')

    Fixture.extension_binding = True
    try:
        choose(False)
        budget = '<system-reminder><total_tokens>42</total_tokens></system-reminder>'
        for stream in (False, True):
            before = len(Fixture.calls)
            payload = {'model':'gemini-synthetic','stream':stream,'messages':[
                {'role':'user','content':'已完成的问题'}, {'role':'assistant','content':'已回答'},
                {'role':'user','content':budget}]}
            status, raw = request('/v1/messages', payload, session_id='only-hidden-reminder')
            require(status == 200 and len(Fixture.calls) == before, '只剩关闭的自动提醒时不应生成')
            if stream:
                events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b'data: ')]
                require([event['type'] for event in events] == ['message_start', 'message_delta', 'message_stop']
                        and events[1]['delta']['stop_reason'] == 'end_turn', '空提醒流式结束不完整')
            else:
                reply = json.loads(raw)
                require(reply['stop_reason'] == 'end_turn' and not reply['content']
                        and reply['usage']['output_tokens'] == 0, '空提醒终态应为零用量')
        history = {'model':'gemini-synthetic','messages':[
            {'role':'user','content':'导入历史'},
            {'role':'assistant','content':[{'type':'tool_use','id':'import-read','name':'Read','input':{}}]},
            {'role':'user','content':[{'type':'tool_result','tool_use_id':'import-read','content':'原结果'},
                                      {'type':'text','text':'继续'}]}]}
        before_tools = len(Fixture.tool_completions)
        for top, count in [('A', 1), ('A', 0), ('B', 0), ('C', 0)]:
            verify_sends({**history, 'system':top}, 'extension-import', count)
        require('systemInstruction' not in Fixture.calls[-1]['body'], '导入历史泄漏顶层系统词')
        history['messages'].append({'role':'system','content':'UserPromptSubmit hook additional context: 新规则'})
        verify_sends(history, 'extension-import', 1)
        verify_sends({**history,'system':'D'}, 'extension-import', 0)
        # 从原三档的其它会话导入已闭环工具，分支必须按接手账号的选择登记自己的正文。
        legacy = copy.deepcopy(history)
        legacy['messages'][1]['content'][0]['id'] = 'legacy-read'
        legacy['messages'][2]['content'][0]['tool_use_id'] = 'legacy-read'
        with database:
            database.execute('UPDATE accounts SET agy_v2_preserve_client_context=0 WHERE id=1')
        verify_sends(legacy, 'original-session', 1)
        choose(False)
        legacy['messages'][0]['content'] = '压缩后导入先前的工具'
        before = len(Fixture.calls)
        with ThreadPoolExecutor(max_workers=2) as executor:
            reads = [executor.submit(request, '/v1/messages', {**legacy,'system':top}, session_id='new-session')
                     for top in ('A','B')]
            require(all(item.result()[0] == 200 for item in reads) and len(Fixture.calls) == before + 1,
                    '并发导入旧回执应共享一次派发')
        verify_sends({**legacy, 'system':'C'}, 'new-session', 0)
        require(len(Fixture.tool_completions) == before_tools, '导入的旧工具重复交付')

        for old, new in [(False, False), (False, True), (True, False), (True, True)]:
            choose(old)
            session = f'extension-{old}-{new}'
            before_tools = len(Fixture.tool_completions)
            backfill, prior = open_uncertain_tool(database, request, session, 'tui-session-recovery-' + session)
            require(prior[1].startswith('tui:'), '应持久化原 V2 批次')
            choose(new)
            Fixture.verified_environments.clear()
            Fixture.recovery_scope = prior[1].removeprefix('tui:')
            try:
                for rule, number, count in [('格式', 100, 1), ('格式', 200, int(new)), ('格式', 100, 0),
                                            ('单测', 100, 1), ('单测', 100, 0)]:
                    text = f'<total_tokens>{number} tokens left</total_tokens>'
                    project = f'<system-reminder>CLAUDE.md\n只检查{rule}</system-reminder>'
                    resumed = {**backfill, 'messages':[{'role':'system', 'content':text}, *backfill['messages'],
                               {'role':'user','content':project}, {'role':'user','content':'继续'}]}
                    verify_sends(resumed, session, count)
                    if count:
                        sent = [part.get('text', '') for row in Fixture.calls[-1]['body']['contents'] for part in row['parts']]
                        require(project in sent and any(text in part for part in sent) == new, '独立追问未按实际选项投递')
                options = database.execute(
                    "SELECT e.options FROM agy_tool_receipts r LEFT JOIN agy_tool_client_extensions e "
                    "ON r.batch_key=e.batch_key WHERE r.session_scope=? AND substr(r.call_key,1,4)='tui:'",
                    (prior[1],)).fetchall()
                require(len(options) == 2 + int(new) and all(int(row[0]) == 4 * int(new) for row in options),
                        '独立追问缺少对应的冻结选项')
                require(len(Fixture.tool_completions) == before_tools + 1, '独立追问重复交付了原工具')
            finally:
                Fixture.recovery_scope = None
    finally:
        Fixture.extension_binding = False
        with database:
            database.execute('UPDATE accounts SET agy_v2_preserve_client_context=0,agy_keep_token_budget=0 WHERE id=1')


def verify_tui_session_recovery(database, request):
    """在公开 Messages 入口验证旧作业未知时的独立追问。@param database 隔离 SQLite。@param request 真实 HTTP 夹具。@return 无。"""
    for streaming in (False, True):
        session = f'synthetic-recovery-{streaming}'
        mode = f'tui-session-recovery-{streaming}'
        backfill, prior = open_uncertain_tool(database, request, session, mode)
        # 模拟断线后仍待核对的 V2 回执。原始结果和尝试所有者沿真实回填写入。
        with database:
            database.execute("UPDATE agy_tool_receipts SET session_scope=?, phase='sending' WHERE batch_key=?",
                             ('tui:' + prior[1], prior[0]))
        before, before_tools = len(Fixture.calls), len(Fixture.tool_completions)
        status, raw = request('/v1/messages', backfill, session_id=session)
        require(status == 409 and json.loads(raw)['error']['code'] == 'AGY_TUI_SESSION_UNCERTAIN',
                '原样回填没有返回原轮待核对状态')
        system_only = {**backfill, 'messages':[*backfill['messages'], {'role':'system','content':'合成补充'}]}
        resumed = {**backfill, 'stream':streaming, 'messages':[*backfill['messages'], {'role':'user','content':'继续'}]}
        changed = copy.deepcopy(resumed)
        changed['messages'][-2]['content'][0]['content'] = '被替换的结果'
        # 原主体的未决回填受防重保护，跨会话或跨调用方则属于工具归属不匹配。
        for payload in (system_only, changed):
            status, raw = request('/v1/messages', payload, session_id=session)
            error = json.loads(raw)['error']
            require(status == 409 and error['type'] == 'api_error'
                    and error['message'].startswith('AGY_TOOL_CONTINUATION_TERMINAL：'),
                    '仅变更系统补充或旧结果时应保留未决工具保护')
        for sid, token in (('different-' + session, 'synthetic-key'), (session, 'synthetic-both-key')):
            status, raw = request('/v1/messages', resumed, session_id=sid, key=token)
            error = json.loads(raw)['error']
            require(status == 400 and error['type'] == 'invalid_request_error' and 'AGY_TOOL_RESULT_MISMATCH' in error['message'],
                    '会话或调用方错配时未返回工具归属错误')
        require(len(Fixture.calls) == before and len(Fixture.tool_completions) == before_tools,
                '受控拒绝进入原生发送或工具回填边界')
        Fixture.verified_environments.clear()
        Fixture.recovery_scope = prior[1]
        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                requests = [executor.submit(request, '/v1/messages', resumed, session_id=session) for _ in range(2)]
                replies = [item.result() for item in requests]
        finally:
            Fixture.recovery_scope = None
        require(len(Fixture.calls) == before + 1 and len(Fixture.tool_completions) == before_tools,
                '原会话的并发追问应共享一次实际派发并保留原回填次数')
        for status, raw in replies:
            require(status == 200, f'并发追问失败，HTTP {status}')
            if streaming:
                events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b'data: ')]
                text = ''.join(event.get('delta', {}).get('text', '') for event in events)
                reasons = [event['delta']['stop_reason'] for event in events if event['type'] == 'message_delta']
                require(text == '合成回复' and reasons == ['end_turn']
                        and sum(event['type'] == 'message_stop' for event in events) == 1,
                        '并发追问的流式正文或终态错误')
            else:
                reply = json.loads(raw)
                require(reply['stop_reason'] == 'end_turn' and reply['content'] == [{'type':'text', 'text':'合成回复'}],
                        '并发追问的普通正文或终态错误')
        require(database.execute('SELECT phase,attempt_id,body_key FROM agy_tool_receipts WHERE batch_key=?',
                                 (prior[0],)).fetchone() == ('sending', prior[2], prior[3]),
                '独立追问改变了原轮待核对回执')


def verify_usage_records(database, request) -> dict:
    """核对真实 HTTP 入口与 SQLite 账本。@param database 独立只读查询使用的连接。@param request 合成令牌的网关请求函数。@return 验证摘要。"""
    version = 'model-price-repo-7d9f0ab97-sub2api-main'
    attempt_ids = set()

    def verify_attempt(expected_output, expected_partial, expected_cost, model=None):
        attempt = Fixture.calls[-1]
        attempt_id = attempt['request']['request_id']
        attempt_ids.add(attempt_id)
        until = time.monotonic() + 5
        row = None
        while row is None and time.monotonic() < until:
            row = database.execute(
                'SELECT account_id,model,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,partial,price_version,cost_usd '
                'FROM usage_records WHERE record_id=?', (attempt_id,),
            ).fetchone()
            if row is None:
                time.sleep(.01)
        require(row is not None, '真实 AGY 尝试缺少账本记录')
        require(model is None or attempt['model'] == model, '夹具没有路由到预期的实际目录型号')
        require(row[:8] == (1, attempt['model'], 60, expected_output, 40, 0, expected_partial, version),
                '实际型号、计量字段或完整性不符：' + str(row[:8]))
        require(row[8] is None if expected_cost is None else row[8] is not None and abs(row[8]-expected_cost) < 1e-12,
                '折算费用不符：' + str(row[8]))

    def native_path(model, streaming):
        action = 'streamGenerateContent?alt=sse' if streaming else 'generateContent'
        return f'/v1beta/models/{model}:{action}'

    def native_body(text):
        return {'contents': [{'role': 'user', 'parts': [{'text': text}]}]}

    model = 'gemini-4-neon'
    for streaming in (False, True):
        status, _ = request(native_path(model, streaming), native_body('usage-ledger-complete'))
        require(status == 200, '原生 Gemini 入口生成失败')
        verify_attempt(27, 0, .000591, 'gemini-4-neon-high')
        status, _ = request('/v1/messages', {
            'model': model, 'stream': streaming,
            'messages': [{'role': 'user', 'content': 'usage-ledger-complete'}],
        })
        require(status == 200, 'Messages 入口反重力生成失败')
        verify_attempt(27, 0, .000591)
    status, _ = request(native_path('gemini-synthetic', False), native_body('usage-ledger-complete'))
    require(status == 200, '目录中未定价型号的生成失败')
    verify_attempt(27, 0, None, 'gemini-synthetic')

    status, raw = request(native_path(model, True), native_body('usage-ledger-eof'))
    require(status == 200 and '合成首帧' in raw.decode(), '意外 EOF 用例缺少首帧')
    verify_attempt(14, 1, .000396)
    value = Request(
        'http://127.0.0.1:5674' + native_path(model, True),
        data=json.dumps(native_body('usage-ledger-cancel')).encode(),
        headers={'x-api-key': 'synthetic-key', 'content-type': 'application/json'},
    )
    with urlopen(value, timeout=8) as response:
        require(response.readline().startswith(b'data: '), '取消用例缺少首帧')
    require(Fixture.cancelled.wait(5), '取消用例缺少原作业取消信号')
    verify_attempt(14, 1, .000396)

    for mode, expected, attempts, refreshes in [('usage-ledger-connection-error', 502, 1, 0),
                                                 ('capacity-error', 429, 1, 0), ('auth-always', 502, 2, 1)]:
        before, refreshed = len(Fixture.calls), Fixture.refreshes
        status, raw = request(native_path(model, False), native_body(mode))
        require(status == expected and json.loads(raw)['error']['code'] == expected
                and len(Fixture.calls) - before == attempts and Fixture.refreshes - refreshed == refreshes,
                f'失败用例 {mode} 的状态、尝试或刷新次数错误')
    require(request(native_path('gemini-unknown', False), native_body('local-rejection'))[0] == 404,
            '未知目录型号的本地拒绝错误')
    rows = database.execute('SELECT record_id FROM usage_records').fetchall()
    require(len(rows) == 7 and {row[0] for row in rows} == attempt_ids,
            '纯错误、拒绝或断连写入了账本，或实际尝试重复写入')
    return {'passed': True, 'usage_records': len(rows), 'checks': [
        'Gemini 与 Messages 的 JSON 和 SSE', '实际目录模型和价格版本',
        '缓存、思考量及累计最大值', '未知单价保留空值', '意外 EOF 和取消单次部分记账',
        '纯 401、429、连接失败和本地拒绝零账本记录',
    ]}


def verify_scheduling(database, request) -> dict:
    """验证发送、搜索、同会话重试和后台刷新。@param database 隔离库。@param request HTTP 夹具。@return 验证摘要。"""
    base = '/v1beta/models/gemini-synthetic:generateContent'
    session = 'synthetic-paced-session'

    def send(text):
        return request(base, {'contents':[{'role':'user','parts':[{'text':text}]}]}, session_id=session)[0]

    with database:
        database.execute("UPDATE accounts SET concurrency=3,rpm_limit=300 WHERE id=1")
        database.execute("UPDATE account_credential_states SET generation=2 WHERE account_id=1")
    with ThreadPoolExecutor(max_workers=3) as workers:
        require(list(workers.map(send, ('pacing-1', 'pacing-2', 'pacing-3'))) == [200, 200, 200],
                '同账号三个并发请求未全部平滑发送')
    require(send('auth-recover') == 200 and Fixture.refreshes == 1, '同会话凭据恢复未完成')
    status, raw = request('/v1/messages', {
        'model':'gemini-synthetic',
        'messages':[{'role':'user','content':'合成搜索'}],
        'tools':[{'type':'web_search_20250305','name':'web_search','max_uses':1}],
    }, session_id=session)
    require(status == 200 and json.loads(raw)['usage']['server_tool_use']['web_search_requests'] == 1,
            'WebSearch 未在真实私有流收口')
    times = [Fixture.submission_times[call['request']['request_id']] for call in Fixture.calls]
    gaps_ms = [round((second - first) * 1000, 1) for first, second in zip(times, times[1:])]
    require(len(times) == 6 and min(gaps_ms) >= 190, f'200ms 节拍越界：{gaps_ms}')
    status, raw = request('/admin/accounts/1/scheduling', admin=True)
    summary = json.loads(raw)
    require(status == 200 and len(summary['snapshot']['events']) == len(times) and
            summary['summary']['submissions_last_60s'] == len(times) and summary['summary']['bound_sessions'] == 1,
            '真实发送点或同会话绑定与管理观测不符')
    next_before = database.execute('SELECT last_admitted_at_ms FROM gateway_account_send_state WHERE account_id=1').fetchone()
    require(request('/v1beta/models/gemini-unknown:generateContent',
                    {'contents':[{'parts':[{'text':'本地拒绝'}]}]})[0] == 404 and
            database.execute('SELECT last_admitted_at_ms FROM gateway_account_send_state WHERE account_id=1').fetchone() == next_before,
            '本地拒绝写入发送节拍')

    original_usage = json.loads(database.execute('SELECT usage_data FROM accounts WHERE id=1').fetchone()[0])
    now = datetime.now(timezone.utc)
    observed_at = int(now.timestamp() * 1000)

    def quota(reset):
        return {'groups': {'observed_at_ms':observed_at, 'items': [{'windows':[
            {'id':'gemini-5h','period':'5h','remaining_fraction':.75,'reset_at':reset.isoformat()},
        ]}]}}

    fresh = quota(now + timedelta(hours=1))
    old = quota(now - timedelta(seconds=30))
    for email in ('synthetic@example.test', 'reset@example.test'):
        Fixture.quota_observations[email] = {
            'capabilities':original_usage['capabilities'],
            'platform_quota':fresh,
        }

    def await_quota(account_id):
        until = time.monotonic() + 20
        while time.monotonic() < until:
            row = database.execute('SELECT usage_data FROM accounts WHERE id=?', (account_id,)).fetchone()
            if json.loads(row[0]).get('platform_quota') == fresh:
                return
            time.sleep(.05)
        raise ValueError(f'账号 {account_id} 的后台额度观测未写入数据库')

    require(send('capacity-error') == 429, '上游配额错误的公开状态错误')
    await_quota(1)
    require(send('capacity-error') == 429 and Fixture.quota_checks.count('synthetic@example.test') == 1,
            '连续上游额度错误重复触发了刷新')
    old_usage = json.dumps({**original_usage, 'platform_quota':old})
    with database:
        database.execute("""INSERT INTO accounts(id,name,email,platform,token,device_id,auth_type,access_token,
            refresh_token,oauth_expires_at,concurrency,usage_data)
            VALUES(2,'synthetic-reset','reset@example.test','antigravity','','','oauth','synthetic-at-2',
                   'synthetic-rt-2','2099-01-01T00:00:00Z',1,?)""", (old_usage,))
        database.execute("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES(2,1,'ready',1)")
    await_quota(2)
    require(Fixture.quota_checks == ['synthetic@example.test', 'reset@example.test'],
            '到期扫描刷新了无关账号或重复查询')
    return {'passed':True, 'evidence':'real_http_sqlite_synthetic_sender', 'minimum_pacing_gap_ms':min(gaps_ms),
            'tracked_submissions':len(times), 'quota_refreshes':len(Fixture.quota_checks),
            'checks':['并发生成、401 同会话重试及 WebSearch 共用节拍','本地拒绝保持发送状态',
                      '上游 429 触发刷新并去重','到期扫描将新观测写入 SQLite']}


def inside(usage_ledger_only=False, scheduling_only=False) -> dict:
    """在隔离容器执行真实 HTTP 与 SQLite 验证。@param usage_ledger_only 仅验证账本。@param scheduling_only 仅验证调度。@return 测试摘要。"""
    for port in (8765,8091):
        server=ThreadingHTTPServer(('127.0.0.1',port),Fixture)
        threading.Thread(target=server.serve_forever,daemon=True).start()
    output=open('/state/gateway.log','wb')
    child=subprocess.Popen(['/opt/gateway'],stdout=output,stderr=subprocess.STDOUT)
    def request(path,body=None,key='synthetic-key',admin=False,*,method=None,session_id=None,request_ids=None):
        headers={'x-api-key':'synthetic-admin' if admin else key}
        if path == '/v1/messages':
            headers['user-agent'] = 'python-httpx/0.28.1'
        if body is not None:headers['content-type']='application/json'
        if session_id is not None:headers['x-session-id']=session_id
        data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
        value=Request('http://127.0.0.1:5674'+path,data=data,headers=headers,method=method)
        try:
            with urlopen(value,timeout=8) as response:
                if request_ids is not None:request_ids.append(response.headers['x-cc2api-request-id'])
                return response.status,response.read()
        except HTTPError as error:return error.code,error.read()
    try:
        until=time.monotonic()+30
        while time.monotonic()<until:
            if child.poll() is not None:raise ValueError('合成网关启动失败')
            try:
                request('/api/hello')
                break
            except OSError:time.sleep(.1)
        database=sqlite3.connect('/state/gateway.sqlite')
        with database:
            database.execute("INSERT INTO accounts(id,name,email,platform,token,device_id,auth_type,access_token,refresh_token,oauth_expires_at,concurrency,auto_telemetry,auto_poll_usage,usage_data) VALUES(1,'synthetic','synthetic@example.test','antigravity','','','oauth','synthetic-at-1','synthetic-rt','2099-01-01T00:00:00Z',1,0,0,?)",
                (json.dumps({'capabilities':{'model_mappings':{
                    'gemini-synthetic':'MODEL_PLACEHOLDER_M36','gemini-synthetic-low':'MODEL_PLACEHOLDER_M37',
                    'claude-synthetic':'MODEL_PLACEHOLDER_M320','claude-synthetic-high':'MODEL_SYNTHETIC_CLAUDE_HIGH',
                    'gemini-4-neon-low':'MODEL_SYNTHETIC_NEON_LOW','gemini-4-neon-high':'MODEL_SYNTHETIC_NEON_HIGH',
                    'gemini-4-hydrogen-medium':'MODEL_SYNTHETIC_HYDROGEN_MEDIUM',
                }}}),))
            database.execute("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES(1,1,'ready',1)")
            database.executemany("INSERT INTO api_tokens(name,token,allowed_accounts,status) VALUES('synthetic',?,'1','active')",[('synthetic-key',),('synthetic-other',)])
        if usage_ledger_only:
            return verify_usage_records(database, request)
        if scheduling_only:
            return verify_scheduling(database, request)
        base='/v1beta/models/gemini-synthetic:'
        body={'contents':[{'role':'user','parts':[{'text':'合成问题'}]}],'generationConfig':{'temperature':.2,'topP':.8,'maxOutputTokens':128}}
        status,raw=request('/v1beta/models')
        names=[item['name'] for item in json.loads(raw)['models']]
        require(status==200 and names==[
            'models/claude-synthetic','models/claude-synthetic-high',
            'models/gemini-4-hydrogen','models/gemini-4-neon','models/gemini-synthetic',
        ],'公开目录未按 Gemini 基础名称聚合')
        before=len(Fixture.calls)
        for action in ('generateContent','streamGenerateContent?alt=sse'):
            status,raw=request('/v1beta/models/gemini-unknown:'+action,body)
            require(status==404 and json.loads(raw)['error']['status']=='NOT_FOUND','未知模型错误码错误')
        require(len(Fixture.calls)==before,'未知模型进入发送边界')
        catalog=database.execute('SELECT usage_data FROM accounts WHERE id=1').fetchone()[0]
        with database:
            database.execute("UPDATE accounts SET usage_data='{}' WHERE id=1")
        require(request(base+'generateContent',body)[0]==503,'目录未观测时应保留503')
        with database:
            database.execute('UPDATE accounts SET usage_data=? WHERE id=1',(catalog,))
            database.execute("UPDATE account_credential_states SET phase='reconcile' WHERE account_id=1")
        require(request(base+'generateContent',body)[0]==503,'目录已知模型暂不可用时应返回503')
        require(len(Fixture.calls)==before,'待对账模型进入发送边界')
        with database:
            database.execute("UPDATE account_credential_states SET phase='ready' WHERE account_id=1")
        status,raw=request(base+'generateContent',body);require(status==200 and json.loads(raw)['usageMetadata']['totalTokenCount']==7,'真实非流式聚合失败')
        status,raw=request(base+'streamGenerateContent?alt=sse',body);require(status==200 and raw.startswith(b'data: ') and b'[DONE]' not in raw,'真实SSE协议失败')
        cases=[
            ('gemini-4-neon',{'thinkingLevel':'LOW','thinkingBudget':-1,'includeThoughts':True},'generateContent','gemini-4-neon-low','MODEL_SYNTHETIC_NEON_LOW'),
            ('gemini-4-neon',None,'streamGenerateContent?alt=sse','gemini-4-neon-high','MODEL_SYNTHETIC_NEON_HIGH'),
            ('gemini-4-hydrogen',{'thinkingBudget':1025},'generateContent','gemini-4-hydrogen-medium','MODEL_SYNTHETIC_HYDROGEN_MEDIUM'),
            ('gemini-4-hydrogen',None,'generateContent','gemini-4-hydrogen-medium','MODEL_SYNTHETIC_HYDROGEN_MEDIUM'),
            ('gemini-4-neon-low',{'thinkingLevel':'HIGH'},'generateContent','gemini-4-neon-low','MODEL_SYNTHETIC_NEON_LOW'),
            ('gemini-synthetic',{'thinkingLevel':'LOW'},'generateContent','gemini-synthetic-low','MODEL_PLACEHOLDER_M37'),
            ('gemini-synthetic',{'thinkingLevel':'HIGH'},'generateContent','gemini-synthetic','MODEL_PLACEHOLDER_M36'),
        ]
        for model,thinking,action,resolved,native_model in cases:
            candidate=copy.deepcopy(body)
            if thinking is not None:candidate['generationConfig']['thinkingConfig']=thinking
            status,_=request('/v1beta/models/'+model+':'+action,candidate)
            sent=Fixture.calls[-1]
            require(status==200 and (sent['model'],sent['native_model'])==(resolved,native_model),'Gemini 目录型号与执行ID不匹配')
            require(sent['body']==body,'档位字段进入了原生正文或改动其他入站参数')
        before=len(Fixture.calls)
        for model,thinking,expected in [
            ('gemini-4-neon',{'thinkingLevel':'MEDIUM'},404),
            ('gemini-4-neon-medium',None,404),
            ('gemini-4-neon',{'thinkingLevel':'broken'},400),
            ('gemini-4-neon',{'thinkingBudget':True},400),
        ]:
            candidate=copy.deepcopy(body)
            if thinking is not None:candidate['generationConfig']['thinkingConfig']=thinking
            status,_=request('/v1beta/models/'+model+':generateContent',candidate)
            require(status==expected,'Gemini 无可用档位或无效参数的错误不符')
        require(len(Fixture.calls)==before,'未匹配的型号进入发送边界')

        for streaming in (False, True):
            payload = {'contents':[{'parts':[{'text':'visible-stop'}]}],'generationConfig':{'stopSequences':['结束']}}
            route = 'streamGenerateContent?alt=sse' if streaming else 'generateContent'
            status, raw = request(base+route, payload)
            frames = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b'data: ')] if streaming else [json.loads(raw)]
            text = ''.join(p.get('text','') for f in frames for c in f.get('candidates',[]) for p in c.get('content',{}).get('parts',[]))
            require(status == 200 and text == '原文' and any(f.get('usageMetadata',{}).get('totalTokenCount') == 11 for f in frames),
                    'Gemini 跨帧停止词、用量或普通结果不符')
            status, raw = request('/v1/messages', {'model':'gemini-synthetic','stream':streaming,'stop_sequences':['结束'],'top_k':32,
                'messages':[{'role':'user','content':'visible-stop'}]})
            if streaming:
                events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b'data: ')]
                result = next(e['delta'] for e in events if e['type']=='message_delta')
                text = ''.join(e.get('delta',{}).get('text','') for e in events)
            else:
                result = json.loads(raw)
                text = ''.join(b.get('text','') for b in result['content'])
            require(status == 200 and text == '原文' and result['stop_sequence'] == '结束' and result['stop_reason'] == 'stop_sequence',
                    'Messages 停止词或终态错误')
            require(Fixture.calls[-1]['body']['generationConfig']['topK']==32, 'Messages 遗失 top_k')

        status, raw = request(base+'generateContent', {'contents':[{'parts':[{'text':'visible-stop-tool'}]}],
            'generationConfig':{'stopSequences':['结束']}})
        require(status == 200 and Fixture.stopped_tool.is_set() and b'functionCall' not in raw,
                '命中停止词后仍发布了工具或原轮未收口')

        # 两个公开协议分别验证新问题与旧结果的共同入口，并核对实际交给发送器的内容。
        old_result = {'id':'old-b','name':'lookup','response':{'value':'历史标记','inlineData':'业务原文'}}
        rows = [{'role':'user','parts':[{'text':'历史起点'}]},
                {'role':'model','parts':[{'functionCall':{'id':'old-a','name':'lookup','args':{}}}]},
                {'role':'user','parts':[{'text':'旧回填备注'},{'functionResponse':old_result},{'text':'当前新问题'}]}]
        for streaming in (False, True):
            previous = len(Fixture.calls)
            operation = 'streamGenerateContent?alt=sse' if streaming else 'generateContent'
            status, raw = request(base+operation, {'contents':rows})
            require(status == 200 and '合成回复' in raw.decode(), 'Gemini 旧工具结果及新问题未完成')
            require(Fixture.calls[-1]['request']['request_id'] not in Fixture.messages_history_attempts,
                    'Gemini 业务 JSON 被标为 Messages 协议块')
            require(len(Fixture.calls) == previous+1 and Fixture.calls[-1]['body']['contents'] == rows,
                    '旧资料丢失或重复生成')
            orphan = {'type':'tool_result','tool_use_id':'old-b','content':'历史标记'}
            status, raw = request('/v1/messages', {'model':'gemini-synthetic','stream':streaming,
                'messages':[{'role':'user','content':[orphan,{'type':'text','text':'当前新问题'}]}]})
            require(status == 200 and '合成回复' in raw.decode(), 'Messages 孤立历史及新问题未完成')
            require(Fixture.calls[-1]['request']['request_id'] in Fixture.messages_history_attempts,
                    'Messages 工具结果缺少受信入站来源')
            sent = Fixture.calls[-1]['body']['contents'][-1]['parts']
            require(len(Fixture.calls) == previous+2 and sent[0]['functionResponse'] ==
                    {'id':'old-b','response':{'result':'历史标记'}} and sent[1] == {'text':'当前新问题'},
                    'Messages 孤立结果被误配、丢失或重复生成')
        require(not Fixture.tool_completions, '旧记录被用作活跃工具回填')

        tool_base='/v1beta/models/gemini-4-neon:generateContent'
        tool=copy.deepcopy(body);tool['tools']=[{'functionDeclarations':[{'name':'synthetic_tool','parameters':{'type':'OBJECT','properties':{'x':{'type':'INTEGER'}}}}]}]
        tool['generationConfig']['thinkingConfig']={'thinkingLevel':'LOW'}
        status,raw=request(tool_base,tool);require(status==200 and Fixture.calls[-1]['model']=='gemini-4-neon-low','首工具轮失败')
        response=json.loads(raw)
        require(Fixture.waiting.wait(2),'原工具轮归属缺失')
        continuation=copy.deepcopy(tool)
        continuation['generationConfig']['thinkingConfig']={'thinkingLevel':'HIGH'}
        continuation['contents']+=[response['candidates'][0]['content'],{'role':'user','parts':[{'functionResponse':{'id':'synthetic-call','name':'synthetic_tool','response':{'value':'真实合成结果'}}}]}]
        previous=len(Fixture.calls)
        require(request(tool_base,continuation,key='synthetic-other')[0]==400,'跨调用方结果被接纳')
        wrong=copy.deepcopy(continuation);wrong['contents'][-1]['parts'][0]['functionResponse']['id']='other'
        require(request(tool_base,wrong)[0]==400,'错误工具ID被接纳')
        wrong['contents'][-1]['parts'].append({'text':'另外一个真实问题'})
        require(request(tool_base,wrong)[0]==400 and not Fixture.tool_completions,
                '额外用户文字改变了真实在途工具的归属')
        require(len(Fixture.calls)==previous,'错误结果进入模型发送边界')
        with database:
            database.execute("UPDATE account_credential_states SET phase='reconcile' WHERE account_id=1")
        require(request(tool_base,continuation)[0]==503,'待对账凭据被发布')
        require(Fixture.tool_drained.is_set() and len(Fixture.calls)==previous,'待对账期间旧工具没有独立收口')
        with database:
            database.execute("UPDATE account_credential_states SET phase='ready',generation=2 WHERE account_id=1")
            database.execute("UPDATE accounts SET access_token='synthetic-at-2' WHERE id=1")
        status,raw=request(tool_base,continuation)
        require(status==200 and json.loads(raw)['candidates'][0]['content']['parts'][0]['text']=='合成回复','concurrency=1续轮失败')
        require(Fixture.calls[-1]['model']=='gemini-4-neon-low','续轮改变了已绑定的型号')
        require(Fixture.tool_finished.is_set(),'真实工具回填未完成')
        require(request(tool_base,continuation)==(status,raw) and len(Fixture.calls)==previous+1,
            '重复工具结果未返回原响应或再次提交模型')
        require(len(Fixture.tool_completions)==1,'原生工具结果重复回填')
        for mode,operation,expected in [('control-502','generateContent',502),
                ('control-after-frame','streamGenerateContent?alt=sse',200)]:
            Fixture.tool_finished.clear()
            Fixture.tool_drained.clear()
            failed=copy.deepcopy(tool)
            failed['contents'][0]['parts'][0]['text']='replay-'+mode
            status,raw=request(tool_base,failed)
            require(status==200,'错误终态用例缺少原工具轮')
            failed['contents']+=[json.loads(raw)['candidates'][0]['content'], continuation['contents'][-1]]
            before,before_tools=len(Fixture.calls),len(Fixture.tool_completions)
            path=tool_base.rsplit(':',1)[0]+':'+operation
            first=request(path,failed)
            require(first[0]==expected and b'AGY' in first[1],'接续错误未返回实际原生终态')
            # 夹具使用普通 AGY 模式。物理收口后，首帧前的暂时错误有一次历史恢复机会。
            retry_status, retry_body = request(path,failed)
            submissions = 2 if mode == 'control-502' else 1
            retry_error = json.loads(retry_body)['error']
            require(retry_status == retry_error['code'] == 409 and retry_error['status'] == 'ABORTED'
                and retry_error['details'][0]['reason'] == 'AGY_TOOL_CONTINUATION_TERMINAL'
                and len(Fixture.calls) == before+submissions and len(Fixture.tool_completions) == before_tools+1,
                '失败续轮恢复预算、首帧边界或原工具回填次数错误')
        for mode,expected,attempts,refreshes in [('auth-recover',200,2,1),('capacity-error',429,1,0),('auth-always',502,2,1),('auth-after-frame',200,1,0)]:
            current=copy.deepcopy(body);current['contents'][0]['parts'][0]['text']=mode
            before=len(Fixture.calls);before_refresh=Fixture.refreshes
            action='streamGenerateContent?alt=sse' if mode=='auth-after-frame' else 'generateContent'
            status,raw=request(base+action,current)
            require(status==expected and len(Fixture.calls)-before==attempts and Fixture.refreshes-before_refresh==refreshes,
                '认证恢复预算或首帧门禁错误：'+mode+' '+str((status,len(Fixture.calls)-before,Fixture.refreshes-before_refresh)))
        for mode, operation, expected, code, reason in [
            ('control-400', 'generateContent', 400, 400, 'INVALID_ARGUMENT'),
            ('control-400', 'streamGenerateContent?alt=sse', 400, 400, 'INVALID_ARGUMENT'),
            ('control-502', 'generateContent', 502, 502, 'UNAVAILABLE'),
            ('control-200', 'generateContent', 502, 502, 'UNAVAILABLE'),
            ('control-legacy', 'generateContent', 502, 502, 'UNAVAILABLE'),
            ('control-after-frame', 'streamGenerateContent?alt=sse', 200, 400, 'INVALID_ARGUMENT'),
        ]:
            current = copy.deepcopy(body)
            current['contents'][0]['parts'][0]['text'] = mode
            before = len(Fixture.calls)
            status, raw = request(base + operation, current)
            if mode == 'control-after-frame':
                frames = [json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith('data: ')]
                require(len(frames) == 2 and frames[0].get('candidates'), '控制错误前已交付的 SSE 首帧丢失')
                error = frames[-1]['error']
            else:
                error = json.loads(raw)['error']
            require((status, error['code'], error['status']) == (expected, code, reason)
                and len(Fixture.calls) == before + 1, '原生控制状态投影或提交次数错误：' + mode)
        for protocol in ('gemini', 'messages'):
            for case in ('ordinary', 'terminal', 'after'):
                mode = f'provider-{protocol}-{case}'
                streaming = case != 'ordinary'
                before = len(Fixture.calls)
                if protocol == 'messages':
                    path = '/v1/messages'
                    current = {'model':'gemini-synthetic', 'stream':streaming,
                               'messages':[{'role':'user','content':mode}]}
                else:
                    path = base + ('streamGenerateContent?alt=sse' if streaming else 'generateContent')
                    current = {'contents':[{'role':'user','parts':[{'text':mode}]}]}
                status, raw = request(path, current)
                if case == 'after':
                    events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b'data: ')]
                    require('公开首段' in raw.decode() and b'message_stop' not in raw, '首帧或流错误终态错误')
                    projected = events[-1]['error']
                else:
                    projected = json.loads(raw)['error']
                require(status == (200 if case == 'after' else 400) and len(Fixture.calls) == before + 1,
                        '上游参数错误状态或派发次数错误：' + mode)
                require('generationConfig.responseSchema' in projected['message'] and b'fixture-private' not in raw
                        and (projected.get('status') == 'INVALID_ARGUMENT' if protocol == 'gemini'
                             else projected.get('type') == 'invalid_request_error'), '上游拒绝字段或隐私边界错误')
        current=copy.deepcopy(body);current['contents'][0]['parts'][0]['text']='cancel-stream'
        stream=Request('http://127.0.0.1:5674'+base+'streamGenerateContent?alt=sse',data=json.dumps(current).encode(),
            headers={'x-api-key':'synthetic-key','content-type':'application/json'})
        response=urlopen(stream,timeout=8);require(response.readline().startswith(b'data: '),'取消场景缺少原首帧');response.close()
        require(Fixture.cancelled.wait(5),'SSE断连没有关闭原发送连接')
        require(request(base+'generateContent',body)[0]==200,'取消后原账号许可没有释放')
        with database:database.execute("UPDATE api_tokens SET status='disabled' WHERE token='synthetic-other'")
        require(request('/v1beta/models',key='synthetic-other')[0]==401,'禁用令牌被接纳')
        with database:
            database.execute("INSERT INTO accounts(id,name,email,platform,token,device_id,auth_type,access_token,refresh_token,oauth_expires_at,concurrency,auto_telemetry,auto_poll_usage,usage_data) VALUES(2,'synthetic-two','two@example.test','antigravity','','','oauth','synthetic-two-at','synthetic-two-rt','2099-01-01T00:00:00Z',1,0,0,?)",
                (json.dumps({'capabilities':{'model_mappings':{
                    'gemini-synthetic':'MODEL_PLACEHOLDER_M36','gemini-4-hydrogen-high':'MODEL_SYNTHETIC_HYDROGEN_HIGH',
                }}}),))
            database.execute("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES(2,1,'ready',1)")
            database.execute("INSERT INTO api_tokens(name,token,allowed_accounts,status) VALUES('two','synthetic-two-key','2','active')")
            database.execute("INSERT INTO api_tokens(name,token,allowed_accounts,status) VALUES('both','synthetic-both-key','1,2','active')")
            database.execute('UPDATE accounts SET agy_system_prompt_homoglyph_enabled=1 WHERE id=1')
        before=len(Fixture.calls)
        status,raw=request('/v1beta/models',key='synthetic-two-key')
        require(status==200 and [item['name'] for item in json.loads(raw)['models']]==[
            'models/gemini-4-hydrogen','models/gemini-synthetic',
        ],'公开目录包含令牌范围外的模型')
        status,raw=request('/v1beta/models',key='synthetic-both-key')
        require(status==200 and [item['name'] for item in json.loads(raw)['models']]==names,
            '同一模型的多账号档位未聚合')
        require(request('/v1beta/models/gemini-4-hydrogen:generateContent',
            {**body,'generationConfig':{'thinkingConfig':{'thinkingLevel':'MEDIUM'}}},key='synthetic-two-key')[0]==404,
            '指定档位缺失时使用了令牌范围外的账号或改用其他档位')
        require(request('/v1beta/models/claude-synthetic:generateContent',body,key='synthetic-two-key')[0]==404,
            '其他账号的模型目录进入当前令牌范围')
        require(request('/v1beta/models/gemini-4-neon:generateContent',body,key='synthetic-two-key')[0]==404,
            'Gemini 档位匹配使用了其他账号的目录')
        require(len(Fixture.calls)==before,'令牌范围外的模型进入发送边界')
        status,_=request('/v1beta/models/gemini-4-hydrogen:generateContent',body,key='synthetic-both-key')
        require(status==200 and Fixture.calls[-1]['request']['account_id']==2
            and Fixture.calls[-1]['model']=='gemini-4-hydrogen-high','默认档位优先级未跨账号生效')
        candidate=copy.deepcopy(body);candidate['systemInstruction']={'parts':[{'text':'ABC system 中文'}]}
        for key,account,enabled in [('synthetic-key',1,True),('synthetic-two-key',2,False)]:
            require(request(base+'generateContent',candidate,key=key)[0]==200,'账号独立策略请求失败')
            sent=Fixture.calls[-1]
            require(sent['request']['account_id']==account and sent.get('system_prompt_policy',{}).get('enabled',False)==enabled,'账号策略快照串用')
            require(sent['body']==candidate,'网关改变了原始Gemini入站视图')
        before=len(Fixture.calls);current=copy.deepcopy(candidate);current['contents'][0]['parts'][0]['text']='policy-auth-recover'
        require(request(base+'generateContent',current)[0]==200,'策略认证恢复失败')
        require(len(Fixture.calls)==before+2 and all(value['system_prompt_policy']['enabled'] for value in Fixture.calls[before:]),'认证恢复重新读取了变化后的开关')
        require(database.execute('SELECT agy_system_prompt_homoglyph_enabled FROM accounts WHERE id=1').fetchone()[0]==0,'并发开关变化未进入真实存储')
        require(request(base+'generateContent',candidate)[0]==200 and 'system_prompt_policy' not in Fixture.calls[-1],'后续HTTP没有读取关闭策略')
        with database:
            database.execute('UPDATE accounts SET agy_system_prompt_as_user_reminder=1 WHERE id=1')
        messages = {
            'model': 'gemini-synthetic',
            'max_tokens': 128,
            'system': 'A synthetic application instruction.',
            'messages': [{'role': 'user', 'content': 'reminder-role-fixture'}],
        }
        for key, account in [('synthetic-key', 1), ('synthetic-two-key', 2)]:
            require(request('/v1/messages', messages, key=key)[0] == 200, '两账号 Messages 对照请求失败')
            sent = Fixture.calls[-1]
            require(sent['request']['account_id'] == account, 'Messages 实际出站账号不符')
            sent_body = sent['body']
            if account == 1:
                require(sent['system_prompt_policy']['user_reminder_index'] == 0, '启用账号缺少用户提醒位置')
            else:
                require('system_prompt_policy' not in sent, '关闭账号采用了其它账号的试验设置')
            require(sent_body['systemInstruction']['parts'] == [{'text': messages['system']}]
                and len(sent_body['contents'][0]['parts']) == 1, '私有信封未保留原始历史')
        before, refreshes = len(Fixture.calls), Fixture.refreshes
        messages['messages'][0]['content'] = 'reminder-auth-recover'
        require(request('/v1/messages', messages)[0] == 200, '试验模式的认证恢复失败')
        attempts = Fixture.calls[before:]
        require(len(attempts) == 2 and Fixture.refreshes == refreshes + 1
            and attempts[0]['body'] == attempts[1]['body']
            and attempts[0]['system_prompt_policy'] == attempts[1]['system_prompt_policy']
            and attempts[1]['system_prompt_policy']['user_reminder_index'] == 0, '认证恢复改变了本次 HTTP 的用户提醒')
        messages['messages'][0]['content'] = 'reminder-role-fixture'
        require(request('/v1/messages', messages)[0] == 200
            and 'system_prompt_policy' not in Fixture.calls[-1],
            '后续 HTTP 未读取认证恢复期间保存的关闭值')
        with database:
            database.execute('UPDATE accounts SET agy_v2_preserve_client_context=1 WHERE id=1')
        Fixture.extension_binding = True
        try:
            before, refreshes = len(Fixture.calls), Fixture.refreshes
            extension = {**messages, 'system': 'TOP_PRIVATE', 'messages': [
                {'role': 'user', 'content': 'extension-auth-recover'},
                {'role': 'system', 'content': 'SessionStart: EXACT_SKILL'},
            ]}
            require(request('/v1/messages', extension)[0] == 200, 'V2 扩展认证恢复失败')
            pair = Fixture.calls[before:]
            require(len(pair) == 2 and Fixture.refreshes == refreshes + 1
                    and pair[0]['body'] == pair[1]['body']
                    and json.dumps(pair[0]['body']).count('EXACT_SKILL') == 1
                    and 'TOP_PRIVATE' not in json.dumps(pair), '认证恢复改变了扩展投影或重复注入')
            require(request('/v1/messages', messages)[0] == 200
                    and Fixture.calls[-1]['body']['systemInstruction']['parts'][0]['text'] == messages['system'],
                    '新会话未采用恢复期间更新的账号动作')
        finally:
            Fixture.extension_binding = False
        with database:database.execute('UPDATE accounts SET agy_system_prompt_homoglyph_enabled=1 WHERE id=1')
        for mode in ['policy-no-receipt','policy-wrong-receipt']:
            current=copy.deepcopy(candidate);current['contents'][0]['parts'][0]['text']=mode
            before = len(Fixture.calls)
            status, raw = request(base+'generateContent', current)
            error = json.loads(raw)['error']
            require(status == error['code'] == 502 and error['status'] == 'UNAVAILABLE'
                    and len(Fixture.calls) == before + 1, '缺失或不匹配的策略回执错误状态或派发次数异常')
        require(request('/v1beta/models/claude-synthetic:generateContent',body)[0]==200,'AGY上Claude模型请求失败')
        generation=database.execute('SELECT generation FROM account_credential_states WHERE account_id=1').fetchone()[0]
        refreshes,before=Fixture.refreshes,len(Fixture.calls)
        # 310 秒足够立即启动原生，但需要为后续的请求预算留余量。
        with database:
            database.execute("UPDATE accounts SET oauth_expires_at=strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+310 seconds') WHERE id=1")
        require(request(base+'generateContent',body)[0]==200,'临近到期的凭据未完成请求')
        require(Fixture.refreshes==refreshes+1 and len(Fixture.calls)==before+1,'凭据预刷新次数或提交次数不符')
        require(Fixture.calls[-1]['credential_snapshot']['credential_generation']==generation+1,'原生业务仍收到临近到期的凭据代次')
        with database:
            database.execute("UPDATE accounts SET oauth_expires_at=strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+650 seconds') WHERE id=1")
        require(request(base+'generateContent',body)[0]==200 and Fixture.refreshes==refreshes+1,
            '有效期充足的凭据被重复刷新')
        verify_session_affinity(database, request, base, body)
        # 从真实持久摘要按私有attempt关联，避免用当前账号资料替代历史事实。
        until=time.monotonic()+10
        while time.monotonic()<until:
            attempts=[json.loads(row[0]) for row in database.execute('SELECT summary_json FROM request_diagnostic_attempts')]
            if len(attempts)==len(Fixture.calls) and all(a.get('finished_at') for a in attempts):break
            time.sleep(.02)
        require(len(attempts)==len(Fixture.calls),'真实发送和持久尝试计数不一致')
        by_id={value['request']['request_id']:value for value in Fixture.calls}
        message_roots = set()
        for attempt in attempts:
            source=by_id[attempt['attempt_id']];context=attempt.get('context',{})
            mode = source['body']['contents'][0]['parts'][0].get('text')
            first_part = source['body']['contents'][0]['parts'][0]
            messages_entry = mode in ('reminder-role-fixture', 'reminder-auth-recover', 'extension-auth-recover') or first_part.get('functionResponse',{}).get('id') == 'old-b'
            if mode == 'extension-auth-recover':
                policy = context['system_prompt_policy']
                require(policy['client_extensions_present'] and policy['client_extension_checkpoint']
                        and policy['source'] == 'cortex_native_default' and 'EXACT_SKILL' not in json.dumps(policy),
                        '扩展恢复诊断混淆了内核确认和账号选择')
            messages_entry |= mode == 'visible-stop' and source['body']['generationConfig'].get('topK') == 32
            messages_entry |= isinstance(mode, str) and mode.startswith('provider-messages-')
            if messages_entry:
                message_roots.add(attempt['request_id'])
            expected_protocol = 'anthropic_messages' if messages_entry else 'gemini'
            require(context.get('platform') == 'antigravity' and context.get('entry_protocol') == expected_protocol,
                    '持久尝试的账号平台或公开入站协议不符')
            require(context.get('credential_generation')==source['credential_snapshot']['credential_generation'],'尝试凭据代次漂移')
            require(attempt['account_id']==source['request']['account_id'],'持久尝试跨账号')
            if isinstance(mode, str) and mode.startswith('provider-'):
                require(attempt['status_code'] == 400 and attempt['error_stage'] == 'upstream_model',
                        '模型拒绝的诊断状态或阶段错误')
            if mode in ('control-400', 'control-502', 'control-after-frame'):
                require(attempt['status_code'] == (502 if mode == 'control-502' else 400)
                    and attempt['error_stage'] == 'native_control', '请求记录遗漏控制状态或阶段')
        require(any(a.get('context',{}).get('requested_model')=='claude-synthetic' for a in attempts),'Claude模型记录缺失')
        require(any(a.get('context',{}).get('requested_model')=='gemini-4-neon'
            and a['context'].get('submitted_model')=='MODEL_SYNTHETIC_NEON_LOW' for a in attempts),'档位匹配覆盖了原始请求名')
        recovered=[a for a in attempts if a.get('retry_reason')=='oauth_recovery']
        require(len(recovered)>=4,'401恢复尝试原因缺失')
        roots={row[0]:json.loads(row[1]) for row in database.execute('SELECT request_id,summary_json FROM request_diagnostics')}
        require(len(message_roots) == 13 and all(
            roots[root].get('context', {}).get('entry_protocol') == 'anthropic_messages'
            for root in message_roots), 'Messages 原始 HTTP 协议记录错误')
        replayed = [root for root in roots.values() if root.get('context', {}).get('replay_of_request_id')]
        require(bool(replayed), '工具重放根记录缺失')
        for root in replayed:
            original = roots[root['context']['replay_of_request_id']]
            require(root.get('derived_session_id') and root['derived_session_id'] == original.get('derived_session_id'),
                '工具重放诊断丢失已验证的会话归属')
        for attempt in recovered:
            same=[a for a in attempts if a['request_id']==attempt['request_id']]
            require(len(same)==2 and roots[attempt['request_id']]['attempt_count']==2,'401恢复未保留同根两尝试')
            require(same[0]['context']['credential_generation']!=same[1]['context']['credential_generation'],'401恢复代次未分别记录')
        verify_tui_session_recovery(database, request)
        verify_extension_replays(database, request)
        database.close()
        # 用 JSON 尾随空格精确控制公网正文长度，避免合成模型的用量影响读体断言。
        limit = 100 * 1024 * 1024
        payload = json.dumps({'model':'gemini-synthetic','messages':[{'role':'user','content':'核对长度'}]}).encode()
        for size, expected, submissions in [(limit, 200, 1), (limit + 1, 400, 0)]:
            before = len(Fixture.calls)
            status, _ = request('/v1/messages', payload.ljust(size, b' '))
            require(status == expected and len(Fixture.calls) - before == submissions,
                    f'Messages 读取 {size} 字节的状态或派发次数错误')
        return {'passed':True,'evidence':'real_http_sqlite_synthetic_sender','network':'none','real_model_submissions':0,
            'synthetic_submissions':len(Fixture.calls),'checks':['Messages 100 MiB 边界及超限零派发','真实Gemini目录与令牌','按档位匹配目录、保留精确型号与令牌范围','非流式源usage','SSE','函数签名和结果','错调用方和ID拒绝',
                '待对账期间旧工具独立收口和新模型拒绝','concurrency=1原许可接续','新AT代次','重复回填复用原响应','禁用令牌',
                '明确401仅恢复一次','容量错误零恢复','SSE首帧后零重放','SSE断连关闭原发送和释放许可',
                '原生控制状态在HTTP、SSE尾帧及诊断中一致',
                '两账号策略隔离','认证恢复冻结策略','后续HTTP采用新开关','缺失和错误策略回执拒绝','原始入站视图保持',
                'Messages 提示词位置按账号隔离并冻结到同一 HTTP 的认证恢复',
                'V2 扩展提醒跨认证重试仅注入一次，后续新会话采用新策略',
                'V2 独立历史去重、工具追问开关、项目规则、空提醒本地结束',
                '真实SQLite尝试计数和凭据代次','401同根两尝试及恢复原因','AGY调用Claude平台保持',
                '双账号会话绑定、并发首轮、显式头、Token隔离、暂停和过期','工具重放保留派生会话',
                'AGY V2 409 后同会话并发追问、旧回填防重与已核验历史']}
    finally:
        child.terminate()
        try:child.wait(timeout=5)
        except subprocess.TimeoutExpired:child.kill();child.wait()
        output.close()


def main() -> None:
    """选择明确镜像运行零真实模型的跨层探针。@return 无。"""
    parser=argparse.ArgumentParser();parser.add_argument('--image');parser.add_argument('--inside',action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--usage-ledger-only', action='store_true')
    mode.add_argument('--scheduling-only', action='store_true')
    args = parser.parse_args()
    if args.inside:
        print(json.dumps(inside(args.usage_ledger_only, args.scheduling_only),ensure_ascii=False));return
    require(bool(args.image),'需要明确的测试镜像')
    import docker
    root=Path(__file__).resolve().parents[2]
    folder=Path(tempfile.mkdtemp(prefix='agy-gemini-http-'))
    client=docker.from_env(timeout=15);container=None
    try:
        command = ['/opt/probe.py', '--inside']
        if args.usage_ledger_only:
            command.append('--usage-ledger-only')
        if args.scheduling_only:
            command.append('--scheduling-only')
        container=client.containers.run(args.image,command,entrypoint=['python3'],detach=True,network_mode='none',
            read_only=True,cap_drop=['ALL'],security_opt=['no-new-privileges:true'],mem_limit='768m',pids_limit=256,
            extra_hosts={host:'127.0.0.1' for host in SENDER_HOSTS.values()},tmpfs={'/tmp':'rw,nosuid,nodev,size=64m'},
            volumes={str(root/'services/gateway/target/debug/claude-code-gateway'):{'bind':'/opt/gateway','mode':'ro'},
                str(Path(__file__).resolve()):{'bind':'/opt/probe.py','mode':'ro'},str(folder):{'bind':'/state','mode':'rw'}},
            environment={'DATABASE_DRIVER':'sqlite','DATABASE_DSN':'/state/gateway.sqlite','ADMIN_PASSWORD':'synthetic-admin',
                'V3_RUNTIME_URL':'http://127.0.0.1:8765','V3_INTERNAL_TOKEN':SECRET,'V3_DEPLOYMENT_ID':'synthetic',
                'V3_RELEASE':'synthetic-release','LOG_LEVEL':'warn','TOKIO_WORKER_THREADS':'2'},labels={'vibebench.test-task':'agy-account-runtime'})
        result=container.wait(timeout=110)
        logs=container.logs().decode(errors='replace')
        if result['StatusCode']:
            (root/'.trellis/.runtime/agy-runtime-http-gateway-private.log').write_text((folder/'gateway.log').read_text() if (folder/'gateway.log').exists() else '')
            raise ValueError(logs)
        print(logs.strip())
    finally:
        if container:container.remove(force=True)
        shutil.rmtree(folder)


if __name__=='__main__':main()
