"""在断网容器中连接真实网关、发送器、固定AGY原版和本地TLS合成上游。"""
import argparse
import base64
import copy
import gzip
import io
import hashlib
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import ssl
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
import wave
import zlib
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from source_layout import source_path

ENVIRONMENT='a'*32
ALTERNATE_ENVIRONMENT='b'*32
SECRET='synthetic-internal-proof-at-least-32-bytes'
MODEL='gemini-3.1-pro-preview'
SHARED_MODELS = {MODEL: 'MODEL_PLACEHOLDER_M36', 'gemini-3.8-flash-low': 'MODEL_PLACEHOLDER_M320'}
MESSAGES_LOW_MODEL = MODEL + '-low'
SCHEMA_TOOL_ARGS = {'x': 1, 'action': 'query', 'where': [['count', '>=', 7], ['ready', '==', True]]}
SEARCH_QUERY = 'IANA Example Domains'
SEARCH_URL = 'https://www.iana.org/help/example-domains'
SEARCH_REDIRECT = 'https://vertexaisearch.cloud.google.com/grounding-api-redirect/fixture'
SEARCH_REDIRECT_TITLE = 'IANA Redirect Fixture'
MESSAGES_READ_PATH = '/fixture/large.txt'
COLD_TOOL_PROMPT = '根据本轮已提供的工具结果继续完成原任务。'
CUT_OFF_REWRITE = 'Your response above was cut off mid-stream and only your next message is delivered. Write the complete response again from the start — no apology, no mention of the cut-off.'


def require(condition, message):
    """校验隔离验收条件。@param condition 实际条件。@param message 固定说明。@return 无。"""
    if not condition:
        raise ValueError(message)


def sse_frames(raw):
    """读取隔离回包事件。@param raw SSE 字节。@return 原顺序的事件。"""
    return [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b'data: ')]


def tui_current_input(request):
    """提取最新的原生用户正文。@param request 原版模型请求。@return 原生包装的用户正文或空字符串。"""
    for row in reversed(request.get('contents', [])):
        # 开启已保存的会话时，CLI 可能在当前问题之后附加自己的恢复提示。
        if row.get('role') != 'user':
            continue
        for part in row['parts']:
            text = part.get('text')
            if isinstance(text, str) and text.startswith('<USER_REQUEST>\n'):
                return text
    return ''


class Upstream(BaseHTTPRequestHandler):
    """只处理固定原版经TLS实际发送的合成请求。"""

    protocol_version='HTTP/1.1'
    calls=[]
    requests=[]
    wire=[]
    cancelled=threading.Event()
    png_support=False
    model_catalog_host=None
    model_mappings = {MODEL: SHARED_MODELS[MODEL]}
    held_requests = {}
    messages_search = False
    system_reminder = False
    native_v2_fixture = False
    client_extensions = False
    history_timeout_release = None
    search_held = threading.Event()
    search_release = threading.Event()
    receipt_side_barrier = threading.Barrier(2)

    def log_message(self,*args):
        """避免将请求头体输出到公共日志。@param args 日志参数。@return 无。"""

    def do_POST(self):
        """返回合成初始化响应或真实SSE线字节。@return 无。"""
        raw=bytearray()
        if self.headers.get('transfer-encoding','').lower()=='chunked':
            while True:
                size=int(self.rfile.readline().split(b';',1)[0],16)
                require(len(raw)+size<=67108864,'合成上游请求超过验证预算')
                if not size:
                    while self.rfile.readline()!=b'\r\n':pass
                    break
                raw.extend(self.rfile.read(size));require(self.rfile.read(2)==b'\r\n','chunked请求边界错误')
        else:
            size=int(self.headers.get('content-length','0'))
            require(0<=size<=67108864,'合成上游请求超过验证预算')
            raw.extend(self.rfile.read(size))
        entity_sha256=hashlib.sha256(raw).hexdigest()
        if self.headers.get('content-encoding')=='gzip':
            raw=gzip.decompress(raw)
        self.wire.append({'path':self.path,'content_type':self.headers.get('content-type'),'encoding':self.headers.get('content-encoding'),
            'bytes':len(raw),'prefix':bytes(raw[:4]).hex()})
        Path('/state/wire.json').write_text(json.dumps(self.wire))
        if self.path=='/log' and self.headers.get('content-type')=='application/octet-stream':
            # Clearcut使用独立protobuf上传；空成功响应使真实业务队列按官方逻辑排空。
            self.send_response(200);self.send_header('Content-Length','0');self.end_headers();return
        body=json.loads(raw) if raw else {}
        record={'path':self.path,'body':body,'authorization':self.headers.get('authorization')}
        self.requests.append(record)
        Path('/state/upstream.json').write_text(json.dumps(self.requests))
        if self.messages_search and ':generateContent' in self.path:
            request = body['request']
            require(any('googleSearch' in tool for tool in request['tools']), 'AGY 搜索没有调用原版的联网工具')
            text = request['contents'][0]['parts'][0]['text']
            if text=='Cancelled search fixture':
                self.search_held.set()
                self.search_release.wait(20)
                self.send_response(503);self.send_header('content-length','0');self.end_headers()
                return
            candidate = {'content': {'role':'model','parts':[{'text':'IANA explains reserved example domains.'}]},
                'index':0, 'finishReason':'STOP', 'groundingMetadata': {'webSearchQueries':[text],
                    'groundingChunks':[{'web':{'uri':SEARCH_URL,'title':SEARCH_QUERY}},
                        {'web':{'uri':SEARCH_REDIRECT,'title':SEARCH_REDIRECT_TITLE,'domain':'www.iana.org'}}],
                    'groundingSupports':[{'segment':{'startIndex':0,'endIndex':37},'groundingChunkIndices':[0,1]}]}}
            if text == 'Empty search fixture':
                candidate['groundingMetadata']['groundingChunks'] = []
                candidate['groundingMetadata']['groundingSupports'] = []
            envelope = {'response':{'candidates':[candidate]}} if text != 'Failed search fixture' else {'response':{}}
            raw = json.dumps(envelope).encode()
            self.send_response(200);self.send_header('content-type','application/json')
            self.send_header('content-length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            return
        if ':streamGenerateContent' in self.path:
            record['request_headers']={name.lower():value for name,value in self.headers.items()
                if name.lower() in ('host','content-type','content-length','content-encoding','transfer-encoding',
                    'accept','accept-encoding','user-agent','expect','x-goog-api-client')}
            record['request_header_names']=sorted({name.lower() for name in self.headers.keys()})
            record['proxy_headers']=getattr(self.connection,'request_header_preview',{})
            record['entity_sha256']=entity_sha256
            self.calls.append(record)
            encoded=json.dumps(body)
            if (self.history_timeout_release is not None
                    and COLD_TOOL_PROMPT in tui_current_input(body.get('request', {}))):
                # 保持真实上游连接静默直到网关的首输出截止。
                self.history_timeout_release.wait(160)
                self.close_connection = True
                return
            receipt_side=next((f'AGY_RECEIPT_SIDE_{index}' for index in range(2)
                if f'AGY_RECEIPT_SIDE_{index}' in encoded),None)
            if receipt_side:
                self.receipt_side_barrier.wait(timeout=8)
            for marker, (entered, release) in self.held_requests.items():
                if marker in encoded:
                    entered.set()
                    require(release.wait(90), '隔离容量实验未释放请求')
                    break
            if 'TLS_SYNTHETIC_USAGE_EOF' in encoded:
                self.usage_then_eof(truncated='TLS_SYNTHETIC_EOF_SHORT' in encoded,
                    with_text='TLS_SYNTHETIC_EOF_TEXT' in encoded)
                return
            recover_once = 'AGY_RECEIPT_FAIL_ONCE' in encoded and 'functionResponse' in encoded
            if 'AGY_RECEIPT_FAIL' in encoded and 'functionResponse' in encoded:
                seen = sum('AGY_RECEIPT_FAIL_ONCE' in json.dumps(record['body'])
                    and 'functionResponse' in json.dumps(record['body']) for record in self.calls)
                if not recover_once or seen==1:
                    self.usage_then_eof(truncated=True,with_text=False)
                    return
            rejected=next((result for marker,result in (
                ('TLS_SYNTHETIC_UPSTREAM_UNAVAILABLE',(503,'UNAVAILABLE')),
                ('TLS_SYNTHETIC_UPSTREAM_QUOTA',(429,'RESOURCE_EXHAUSTED')),
                ('AGY_EXECUTOR_UNAUTHENTICATED',(401,'UNAUTHENTICATED')),
            ) if marker in encoded),None)
            if ('AGY_EXECUTOR_QUOTA_ONCE' in tui_current_input(body.get('request', {}))
                    and sum('AGY_EXECUTOR_QUOTA_ONCE' in tui_current_input(call['body'].get('request', {}))
                            for call in self.calls) == 1):
                # 只拒绝主对话的第一次提交，原厂自动重试后正常出字。
                rejected=(429,'RESOURCE_EXHAUSTED')
            if rejected:
                status,reason=rejected
                error=json.dumps({'error':{'code':status,'status':reason,'message':'private synthetic detail'}}).encode()
                self.send_response(status)
                self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(error)))
                self.end_headers()
                self.wfile.write(error)
                return
            tools=body.get('request',body).get('tools',[])
            results='functionResponse' in encoded
            tool='TLS_SYNTHETIC_TOOL' in encoded and not results
            receipt_result_count=None
            if any(marker in encoded for marker in ('AGY_RECEIPT_OWNERSHIP','AGY_RECEIPT_FAIL','AGY_RECEIPT_DROP')) and not receipt_side:
                receipt_result_count=sum('functionResponse' in part for turn in body['request']['contents'] for part in turn['parts'])
                tool=receipt_result_count<2 and not recover_once and not ('AGY_RECEIPT_DROP' in encoded and results)
            deadline_chain='TLS_SYNTHETIC_LONG_TOOL_CHAIN' in encoded
            if deadline_chain:
                returned=sum('functionResponse' in part for content in body['request']['contents']
                    for part in content['parts'])
                tool=returned<6
            parallel_chain='TLS_SYNTHETIC_TOOL_PARALLEL_CHAIN' in encoded
            replay_chain='TLS_SYNTHETIC_TOOL_REPLAY' in encoded
            if parallel_chain or replay_chain:
                returned=sum('functionResponse' in part for content in body['request']['contents']
                    for part in content['parts'])
                count=({0:1,1:1,2:4,6:2} if replay_chain else {0:6,6:4,10:3}).get(returned,0)
                tool=count>0
            cancel='TLS_SYNTHETIC_CANCEL' in encoded
            repeated='TLS_SYNTHETIC_REPEAT' in encoded
            truncated='TLS_SYNTHETIC_TRUNCATED' in encoded
            capacity='TLS_SYNTHETIC_CAPACITY' in encoded
            failed_tool='TLS_SYNTHETIC_TOOL_THEN_ERROR' in encoded
            self.send_response(200)
            self.send_header('Content-Type','text/event-stream')
            self.send_header('Connection','close')
            self.end_headers()
            self.close_connection=True
            tool_id='call_'+('a1b2'*8) if self.png_support else 'synthetic-call'
            if self.system_reminder:
                tool_id = f'call_{len(self.calls):032x}'
            if deadline_chain:tool_id=f'call_{returned+1:032x}'
            if receipt_result_count is not None:tool_id=f'call_{receipt_result_count+1:032x}'
            arguments = SCHEMA_TOOL_ARGS if 'TLS_SYNTHETIC_TOOL_SCHEMA' in encoded else {'x':1}
            part={'functionCall':{'name':'synthetic_tool','args':arguments,'id':tool_id},'thoughtSignature':'c3ludGhldGljLXNpZw=='} if tool else {'text':receipt_side or '本地TLS回复'}
            frames=[{'candidates':[{'index':0,'content':{'role':'model','parts':[part]}}]}]
            if self.messages_search:
                if 'Messages image response fixture' in encoded:
                    image = {'inlineData': {'mimeType': 'image/png', 'data': fixture_png((19, 73, 211))}}
                    frames[0]['candidates'][0]['content']['parts'] = [{'text': '图片前文'}, image, {'text': '图片后文'}]
                names = {entry['name'] for tool in tools for entry in tool.get('functionDeclarations', [])}
                if 'search_web' in names:
                    require(names <= {'search_web','manage_task'}, '独立搜索继承了普通执行工具')
                    if not results and len(body['request']['contents']) == 1:
                        prompt = body['request']['contents'][0]['parts'][0]['text']
                        query = json.loads(prompt.split('</USER_REQUEST>',1)[0].splitlines()[-1])
                        parts = [{'functionCall':{'name':'search_web','args':{'query':query},'id':'call_search'}}]
                        if query=='Tool isolation fixture':
                            parts = [{'functionCall':{'name':'run_command','args':{
                                'CommandLine':'touch /state/forbidden-search-probe','Cwd':'/state'},'id':'call_denied'}}]
                    else:
                        parts = [{'text':'模型总结中的伪造网址 https://irrelevant.example.invalid'}]
                    frames = [{'candidates':[{'index':0,'content':{'role':'model','parts':parts}}]}]
                elif 'WebSearch' in names and 'Messages search fixture' in encoded and not results:
                    parts = [{'functionCall':{'name':'WebSearch','args':{'query':SEARCH_QUERY},'id':'call_msg_search'},
                        'thoughtSignature':'c3ludGhldGljLXNpZw=='}]
                    if 'mcp__fixture__read_item' in names:
                        parts.extend({'functionCall':{'name':'mcp__fixture__read_item','args':{'n':n},'id':f'call_msg_read_{n}'}} for n in (1,2,3))
                    frames = [{'candidates':[{'index':0,'content':{'role':'model','parts':parts}}]}]
                elif 'Read' in names and 'Messages Read truncation fixture' in encoded and not results:
                    part = {'functionCall': {'name': 'Read', 'args': {'file_path': MESSAGES_READ_PATH},
                        'id': 'call_msg_truncated_read'}}
                    frames[0]['candidates'][0]['content']['parts'] = [part]
            if tool and (parallel_chain or replay_chain):
                part['functionCall']['id']=f'call_{returned+1:032x}'
                part['functionCall']['args']={'x':returned+1}
                if replay_chain and count==4:
                    part['functionCall']['name']='synthetic_lookup'
                parts=[part]+[{'functionCall':{'name':'synthetic_lookup' if parallel_chain and i==count-1 else 'synthetic_tool',
                    'args':{'x':returned+i+1},'id':f'call_{returned+i+1:032x}'}}
                    for i in range(1,count)]
                frames=[
                    {'candidates':[{'index':0,'content':{'role':'model','parts':batch}}]}
                    for batch in ([{'text':'准备工具'}],parts[:2],parts[2:]) if batch
                ]
            elif tool and 'TLS_SYNTHETIC_TOOL_PARALLEL' in encoded:
                frames[0]['candidates'][0]['content']['parts'].append(
                    {'functionCall':{'name':'synthetic_tool','args':{'x':2}}})
            if 'AGY_RELIABILITY_LONG' in encoded:
                frames=[{'candidates':[{'index':0,'content':{'role':'model','parts':[{'text':'深思考已开始','thought':True}]}}]},
                    {'candidates':[{'index':0,'content':{'role':'model','parts':[{'text':'长生成结束'}]}}]}]
            if not results and 'AGY_RELIABILITY_SEARCH' in encoded:
                frames=[{'candidates':[{'index':0,'content':{'role':'model','parts':[
                    {'functionCall':{'name':'web_search','id':'fixture-search','args':{'query':'合成查询'}}}]}}]}]
            if not results and 'AGY_RELIABILITY_DUPLICATE' in encoded:
                second=1 if 'AGY_RELIABILITY_DUPLICATE_IDENTICAL' in encoded else 2
                frames=[{'candidates':[{'index':0,'content':{'role':'model','parts':[
                    {'functionCall':{'name':'synthetic_tool','id':'fixture-repeat','args':{'x':x}}}]}}]}
                    for x in (1,second)]
            if not results and 'AGY_RELIABILITY_NUMERIC_ID' in encoded:
                frames=[{'candidates':[{'index':0,'content':{'role':'model','parts':[
                    {'functionCall':{'name':'synthetic_tool','id':17,'args':{'x':1}}}]}}]}]
            if not results and 'AGY_LOCAL_INVALID_WRAPPER' in tui_current_input(body.get('request', {})):
                # 原生包装工具被错误地加上 MCP 前缀。原厂会把本地拒调结果带回同一个用户轮。
                wrong = {'name': 'mcp_flowercaller_call_mcp_tool', 'id': 'call_' + 'e019' * 8,
                         'args': {'ServerName': 'flowercaller', 'ToolName': 'Read',
                                  'Arguments': {'file_path': 'fixture'}, 'toolSummary': '合成调用'}}
                frames[0]['candidates'][0]['content']['parts'] = [{'functionCall': wrong}]
            if repeated:frames*=64
            if capacity:
                error={'error':{'code':429,'status':'RESOURCE_EXHAUSTED','message':'private synthetic detail'}}
                frames=[frames[0],error] if 'TLS_SYNTHETIC_CAPACITY_AFTER_OUTPUT' in encoded else [error]
            if failed_tool:
                frames.append({'error':{'code':503,'status':'UNAVAILABLE'}})
            if not cancel and not truncated and not capacity and not failed_tool:
                frames.append({'candidates':[{'index':0,'content':{'role':'model','parts':[{'text':''}]},'finishReason':'STOP'}],
                    'usageMetadata':{'promptTokenCount':3,'candidatesTokenCount':4,'totalTokenCount':7,'cachedContentTokenCount':2,'thoughtsTokenCount':1}})
                if (self.client_extensions and body.get('requestType') == 'custom_agent'
                        and 'EXTENSION_TRIGGER_COMPACT' in tui_current_input(body['request'])):
                    # 仅首轮上报高用量，促使原厂在下一轮创建真实检查点。
                    frames[-1]['usageMetadata'].update(promptTokenCount=96000, totalTokenCount=96004)
            elif cancel:
                frames*=200
            try:
                if 'AGY_EXECUTOR_SLOW' in encoded:
                    # 模型真的慢：首帧前静默，原厂没有执行器错误。
                    time.sleep(20)
                native=None
                if repeated:
                    value=Request('http://127.0.0.1:8091/internal/status',headers={'authorization':'Bearer '+SECRET})
                    with urlopen(value,timeout=5) as response:state=json.load(response)
                    native=next((process['native']['pid'] for process in state['agy']['processes'] if process.get('native')),None)
                    require(native is not None,'重复帧实验缺少真实原生PID')
                for index,frame in enumerate(frames):
                    if native:os.kill(native,signal.SIGURG)
                    envelope=frame if 'error' in frame else {'response':frame}
                    self.wfile.write(('data: '+json.dumps(envelope,ensure_ascii=False)+'\n\n').encode())
                    self.wfile.flush()
                    if 'AGY_RELIABILITY_LONG' in encoded and index==0:time.sleep(121)
                    if 'AGY_TUI_LONG_STREAM' in encoded and index==0:time.sleep(250)
                    if 'AGY_RECEIPT_DROP' in encoded and results and index==0:
                        time.sleep(5 if 'RECEIPT_GATE_CUTOVER' in encoded else .8)
                    time.sleep(.1 if cancel else .02)
            except OSError:
                if cancel:
                    self.cancelled.set()
            return
        if ':loadCodeAssist' in self.path:
            value={'cloudaicompanionProject':'synthetic-project','currentTier':{'id':'standard-tier','name':'Standard'}}
        elif ':fetchAvailableModels' in self.path:
            value = {'models': {name: {'model': native, 'displayName': name} for name, native in self.model_mappings.items()}}
            if self.client_extensions:
                # 远程摘要需要模型目录给出非空的输入窗口和输出预算。
                value['models'][MODEL].update(maxTokens=131072, maxOutputTokens=16384)
            if self.messages_search or self.native_v2_fixture:
                value.update(defaultAgentModelId=MODEL, agentModelSorts=[{
                    'displayName':'Gemini','groups':[{'displayName':'Gemini','modelIds':[MODEL]}]}])
            if self.messages_search:
                value['webSearchModelIds'] = [MODEL]
                value['models'][MODEL]['supportedMimeTypes'] = {'image/png':True}
            if self.png_support:
                value['models'][MODEL]['supportedMimeTypes']={mime:True for mime in ('image/png','image/jpeg','image/gif','audio/wav')}
                value['defaultAgentModelId']=MODEL
            if self.model_catalog_host and self.headers.get('host')!=self.model_catalog_host:
                value={'models':{}}
        else:
            value={}
        raw=json.dumps(value).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def usage_then_eof(self, *, truncated: bool, with_text: bool):
        """交付用量并按指定方式结束实际 HTTP 响应。@param truncated 截断分块。@param with_text 已交付可见文本。@return 无。"""
        frame={'usageMetadata':{'promptTokenCount':14,'cachedContentTokenCount':9,'totalTokenCount':14}}
        if with_text:
            frame['candidates']=[{'content':{'role':'model','parts':[{'text':'已交付的正文'}]}}]
        data=('data: '+json.dumps({'response':frame},ensure_ascii=False)+'\n\n').encode()
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream')
        self.send_header('Transfer-Encoding','chunked')
        self.send_header('Connection','close')
        self.end_headers()
        self.close_connection=True
        self.wfile.write(('%x\r\n'%len(data)).encode()+data+b'\r\n')
        self.wfile.write(b'200\r\ndata: {' if truncated else b'0\r\n\r\n')
        self.wfile.flush()

    def do_GET(self):
        """提供固定原版启动所需的合成身份，禁止读取真实账号。@return 无。"""
        if self.native_v2_fixture and self.path != '/oauth2/v2/userinfo':
            self.send_error(404)
            return
        require(self.path=='/oauth2/v2/userinfo','原生GET偏离合成身份入口')
        alternate = self.headers.get('authorization') == 'Bearer synthetic-at-2'
        raw=json.dumps({'id':'synthetic-alternate' if alternate else 'synthetic-user',
                        'email':'alternate@example.test' if alternate else 'synthetic@example.test',
                        'verified_email':True}).encode()
        self.send_response(200);self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)


class Proxy(BaseHTTPRequestHandler):
    """将允许的官方目标域终止到隔离TLS夹具，禁止建立外部连接。"""

    userinfo_failures = 0

    def log_message(self,*args):
        """保持连接日志脱敏。@param args 日志参数。@return 无。"""

    def do_CONNECT(self):
        """保留目标主机名与证书校验，在回环处理TLS。@return 无。"""
        host,port=self.path.rsplit(':',1)
        require(port=='443' and host in {'cloudcode-pa.googleapis.com','daily-cloudcode-pa.googleapis.com',
            'oauth2.googleapis.com','play.googleapis.com','aicode.googleapis.com','www.googleapis.com'},'原生请求偏离本地夹具允许的目标')
        if host == 'www.googleapis.com' and Proxy.userinfo_failures != 0:
            # None 模拟代理持续不可用，正数仅拒绝指定次数的握手。
            if Proxy.userinfo_failures is not None:
                Proxy.userinfo_failures -= 1
            self.send_error(503)
            return
        self.send_response(200,'Connection Established')
        self.end_headers()
        self.wfile.flush()
        with self.server.context.wrap_socket(self.connection,server_side=True) as connection:
            connection.request_header_preview={name.lower():value for name,value in self.headers.items()
                if name.lower() in ('host','user-agent','proxy-connection')}
            Upstream(connection,self.client_address,self.server)
        self.close_connection=True


class Binding(BaseHTTPRequestHandler):
    """复用真实网关传输准备边界，返回唯一合成环境。"""
    continuation_mode = 'claim'
    long_generation = False
    tui_stream = False
    progress_prompt_protocol = False
    auto_compact_protocol = False
    agy_request_backend = None
    hold_preparation = None
    alternate = False
    unavailable_accounts = set()

    def log_message(self,*args):
        """保持私有证明不进入日志。@param args 日志参数。@return 无。"""

    def do_GET(self):
        """返回真实发送器的固定绑定或合成请求快照。@return 无。"""
        route, _, query = self.path.partition('?')
        transport_accounts = {'/internal/v3/transport/1': (1, ENVIRONMENT)}
        if self.alternate:
            transport_accounts['/internal/v3/transport/2'] = (2, ALTERNATE_ENVIRONMENT)
        if route in transport_accounts and query in ('', 'tui_oauth_profile=false', 'wake=false&tui_oauth_profile=false'):
            account, environment = transport_accounts[route]
            if account in self.unavailable_accounts:
                self.send_response(503);self.send_header('Content-Length','0');self.end_headers();return
            barrier = type(self).hold_preparation
            if barrier is not None:
                type(self).hold_preparation = None
                entered, release = barrier
                entered.set()
                require(release.wait(20), '隔离续轮准备未解除等待')
            host='flower2api-'+hashlib.sha256(b'synthetic').hexdigest()[:12]+'-'+environment
            value={'account_id':account,'environment_id':environment,'generation':1,'endpoint':f'http://{host}:8091',
                'secret':SECRET,'release_id':'synthetic-release'}
            if self.long_generation:
                value['agy_generation_seconds']=240
            if self.tui_stream:
                value['agy_tui_stream_seconds']=1800
            if self.progress_prompt_protocol:
                value['agy_progress_prompt_protocol'] = 1
            if self.auto_compact_protocol:
                value['agy_auto_compact_protocol'] = 1
            if self.agy_request_backend:
                value['agy_request_backend'] = self.agy_request_backend
            if self.continuation_mode != 'claim':
                value.update(agy_tool_continuation_protocol=1, agy_tool_continuation_mode=self.continuation_mode)
        else:
            from agy_runtime.capture import read_snapshot
            require(self.headers.get('authorization')=='Bearer '+SECRET,'合成快照鉴权错误')
            parts=route.split('/')
            require(len(parts)==6 and parts[1:5]==['internal','v3','native-captures','1']
                and query=='platform=antigravity','合成快照路径错误')
            try:
                value=read_snapshot(Path('/'),1,parts[5])
            except FileNotFoundError:
                self.send_response(404);self.send_header('Content-Length','0');self.end_headers();return
        raw=json.dumps(value).encode()
        self.send_response(200);self.send_header('Content-Length',str(len(raw)));self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        """通过产品写入器核对独立入口旁路，不触发模型。@return 无。"""
        from agy_runtime.capture import save_ingress
        require(self.headers.get('authorization')=='Bearer '+SECRET,'入口旁路鉴权错误')
        # 隔离编排器仅提供本地测试绑定。后台账号核验与环境更新沿未安装的旁路返回。
        if self.path.partition('?')[0] in ('/internal/v3/agy-environments/1', '/internal/v3/agy-environments/2',
                                          '/internal/v3/agy-auth/verify'):
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path == '/internal/v3/agy-capacity/1' and Upstream.held_requests:
            self.capacity_edit()
            return
        parts=self.path.split('/')
        require(len(parts)==6 and parts[1:4]==['internal','v3','agy-ingress']
                and parts[4] in ('1','2'),'入口旁路路径错误')
        value=json.loads(self.rfile.read(int(self.headers['content-length'])))
        require(value['environment_generation']==1,'入口旁路代次错误')
        save_ingress(Path('/state/capture/api/agy-prepared'),int(parts[4]),parts[5],value['ingress'])
        raw=b'{"state":"saved"}';self.send_response(200);self.send_header('content-length',str(len(raw)));self.end_headers();self.wfile.write(raw)

    def capacity_edit(self):
        """用预留的隔离容器额度检验真实网关和发送器的生效顺序。@return 无。"""
        from runtime_files import atomic_json
        value = json.loads(self.rfile.read(int(self.headers['content-length'])))
        operation = value['operation_id']
        state = Request('http://127.0.0.1:5674/admin/runtime/accounts/1/config?capacity_operation=' + operation,
            headers={'x-api-key': 'synthetic-admin'})
        with urlopen(state, timeout=5) as response:
            account = json.load(response)
        require(account['capacity_edit_active'] is True, '网关没有持有原容量操作')
        phase = value['phase']
        if phase == 'prepare':
            require(account['concurrency'] == value['before'], '网关在资源准备前写入了新额度')
        target = value['target'] if phase == 'prepare' else account['concurrency']
        if phase == 'settle' or target > value['before']:
            path = Path('/state/sender.json')
            config = json.loads(path.read_text())
            config['agy']['max_workers'] = target
            atomic_json(path, config)
            body = {'account_id': 1, 'environment_id': ENVIRONMENT, 'generation': 1, 'max_workers': target}
            control = Request('http://127.0.0.1:8091/internal/agy/capacity', data=json.dumps(body).encode(),
                headers={'authorization': 'Bearer ' + SECRET, 'content-type': 'application/json'})
            with urlopen(control, timeout=10) as response:
                require(json.load(response)['max_workers'] == target, '实际发送器额度不符')
        raw = json.dumps({'ok': True, 'operation_id': operation}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def homoglyph_cases(database, request, base, wait_idle):
    """对照真实TLS系统段、历史及策略账本，覆盖暖worker和工具下一HTTP。@param database 合成库。@param request 公共调用。@param base Gemini路径。@param wait_idle 实际收口等待。@return 场景名称。"""
    original='ABC system 中文 {x: 3}\nSYSTEM 漢字 😀'
    converted='ΑΒС ѕуѕtеm 中文 {х: 3}\nЅΥЅΤЕΜ 漢字 😀'
    body={'systemInstruction':{'parts':[{'text':'ABC system 中文 {x: 3}'},{'text':'SYSTEM 漢字 😀'}]},
        'contents':[{'role':'user','parts':[{'text':'ABC system 用户'}]},
            {'role':'model','parts':[{'text':'ABC model 历史'}]},
            {'role':'user','parts':[{'text':'ABC next 用户'}]}],
        'generationConfig':{'maxOutputTokens':128}}
    def enabled(value):
        """修改合成账号的真实持久字段。@param value 新开关。@return 无。"""
        with database:
            database.execute('UPDATE accounts SET agy_system_prompt_homoglyph_enabled=? WHERE id=1',(int(value),))
    def check(value,expected,streaming=False,pending=False):
        """验证一次实际提交及其系统段。@param value 输入。@param expected 预期系统文本。@param streaming 是否SSE。@param pending 是否保留工具许可。@return 公共正文和实际请求。"""
        before=len(Upstream.calls)
        status,raw=request(base+('streamGenerateContent?alt=sse' if streaming else 'generateContent'),value)
        require(status==200,'同形体原生场景失败：'+str(status)+' '+raw.decode()[:250])
        if not pending:wait_idle()
        require(len(Upstream.calls)==before+1,'同形体场景实际入口数不符')
        wire=Upstream.calls[-1]['body']['request']
        require(''.join(part.get('text','') for part in wire['systemInstruction']['parts'])==expected,'实际TLS系统文本转换边界错误')
        return raw,wire
    def native_pid():
        """读取现有worker的实际PID，证明开关变化保持暖进程。@return 原生PID。"""
        value=Request('http://127.0.0.1:8091/internal/status',headers={'authorization':'Bearer '+SECRET})
        with urlopen(value,timeout=5) as response:state=json.load(response)
        return state['agy']['processes'][0]['native']['pid']
    enabled(False)
    _,off=check(body,original);pid=native_pid()
    enabled(True)
    raw,on=check(body,converted)
    require(off['contents']==on['contents'],'系统策略改写了用户或模型历史')
    require(native_pid()==pid,'切换策略重建了暖worker')
    usage=json.loads(raw)['usageMetadata']
    require(usage['cachedContentTokenCount']==2 and usage['thoughtsTokenCount']==1,'策略改写了源缓存或思考用量')
    _,stream=check(body,converted,True)
    require(stream['contents']==off['contents'],'SSE策略改写了历史')
    already=copy.deepcopy(body);already['systemInstruction']={'parts':[{'text':converted}]}
    check(already,converted)
    enabled(False);check(body,original)
    require(native_pid()==pid,'关闭策略改变原生进程归属')
    large=copy.deepcopy(body);large['systemInstruction']={'parts':[{'text':'ABC 中文 😀\n'*65536}]}
    enabled(True)
    before=len(Upstream.calls)
    status, raw = request(base + 'generateContent', large)
    require(400 <= status < 600 and json.loads(raw)['error']['code'] == status,
        '超过原生上下文预算的系统文本未返回对应错误：' + str(status))
    wait_idle()
    require(len(Upstream.calls)==before,'超过原生上下文预算仍产生模型提交')
    large['systemInstruction']={'parts':[{'text':'ABC 中文 😀\n'*4096}]}
    check(large,'ΑΒС 中文 😀\n'*4096)
    tool=copy.deepcopy(body);tool['contents']=[{'role':'user','parts':[{'text':'TLS_SYNTHETIC_TOOL'}]}]
    tool['tools']=[{'functionDeclarations':[{'name':'synthetic_tool','parameters':{'type':'OBJECT','properties':{'x':{'type':'INTEGER'}}}}]}]
    raw,wire=check(tool,converted,pending=True)
    continuation=copy.deepcopy(tool)
    continuation['contents'] += [json.loads(raw)['candidates'][0]['content'],{'role':'user','parts':[
        {'functionResponse':{'id':'synthetic-call','name':'synthetic_tool','response':{'value':'TLS_SYNTHETIC_RESULT'}}}]}]
    # 原工具已向调用方返回时仍占用许可，关闭开关只影响新的HTTP模型轮。
    enabled(False)
    raw,wire=check(continuation,original)
    require('TLS_SYNTHETIC_RESULT' in json.dumps(wire['contents']) and 'synthetic_tool' in json.dumps(wire['contents']),'工具结果或函数名被替换')
    previews=[json.loads(path.read_text()) for path in Path('/state/capture').rglob('snapshots/*.json')]
    require(any(row.get('system_prompt_policy',{}).get('changed') is True and row.get('representation')=='native_cascade_prompt_sections' for row in previews),'缺少实际处理策略及提交视图来源')
    require(any(json.loads(row['decoded_gemini']['body']).get('systemInstruction')==body['systemInstruction'] for row in previews),'转换前已解码视图丢失')
    return ['固定同形映射实际出站','普通和SSE一致','用户及历史保护','重复经过幂等','预算内大文本及超限零提交','暖worker复用','工具下一HTTP策略','源缓存及思考用量','策略账本与入站视图']


def fixture_png(color):
    """生成可核对的像素输入。@param color RGB 像素。@return Base64 PNG。"""
    def chunk(kind, data):
        return struct.pack('>I', len(data))+kind+data+struct.pack('>I', zlib.crc32(kind+data))
    pixels=(b'\0'+bytes(color)*32)*32
    png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',32,32,8,2,0,0,0))
    png+=chunk(b'IDAT',zlib.compress(pixels))+chunk(b'IEND',b'')
    return base64.b64encode(png).decode('ascii')


def verify_png(request, request_ids, wait_idle, database, base):
    """验证历史恢复、工具续轮与真实图片出站。@param request 真实网关入口。@param request_ids 公共请求标识。@param wait_idle 排空观察。@param database 合成账号库。@param base Gemini 路径。@return 脱敏结果。"""

    def set_support(value):
        capabilities={'model_mappings':{MODEL:'MODEL_PLACEHOLDER_M36'}}
        if value is not None:
            capabilities['png_inputs']={MODEL:value}
        with database:
            database.execute('UPDATE accounts SET usage_data=? WHERE id=1',(json.dumps({'capabilities':capabilities}),))

    historical,current=fixture_png((255,0,0)),fixture_png((0,0,255))
    urlsafe=str.maketrans('+/','-_')
    first={'role':'user','parts':[{'text':'历史图'},{'inlineData':{'mimeType':'image/png','data':historical.translate(urlsafe)}}]}
    last={'role':'user','parts':[{'inline_data':{'mime_type':'image/png','data':current.translate(urlsafe).rstrip('=')}}]}
    body={'contents':[first], 'tools':[{'functionDeclarations':[{'name':'synthetic_lookup'}]}],
        'generationConfig':{'responseModalities':['TEXT']}}
    for index in range(76):
        body['contents'].extend([
            {'role':'model','parts':[{'functionCall':{'name':'synthetic_lookup','args':{'index':index}},
                'thoughtSignature':'-_8=' if index % 2 else '-_8'}]},
            {'role':'user','parts':[{'functionResponse':{'name':f'call_{index+1}','response':{'index':index}}}]},
        ])
    body['contents'].append(last)
    set_support(True)
    observed_pid=None
    for count,operation in enumerate(('generateContent','streamGenerateContent?alt=sse'),1):
        status,raw=request(base+operation,body)
        require(status==200,'含工具历史及 PNG 的公共请求失败：'+str(status)+' '+raw.decode()[:350])
        wait_idle()
        require(len(Upstream.calls)==count,'合法请求的上游提交次数错误')
        rid=request_ids[-1]
        deadline=time.monotonic()+8
        while True:
            code,raw=request('/admin/request-diagnostics/'+rid,admin=True)
            if code==200 and (attempts:=json.loads(raw)['attempts']):
                attempt=attempts[-1]
                code,raw=request(f'/admin/request-diagnostics/{rid}/captures/{attempt["attempt_id"]}',admin=True)
                if code==200 and (tls:=(json.loads(raw).get('snapshot') or {}).get('wire_final')):
                    break
            require(time.monotonic()<deadline,'普通AGY请求缺少原生TLS写入快照');time.sleep(.1)
        require(tls['source']=='agy_native_tls' and tls['complete']
            and tls['original_body_sha256']==Upstream.calls[-1]['entity_sha256'], '原生TLS接受实体与回环实收不符')
        require('synthetic-at-1' not in json.dumps(tls),'原生TLS快照包含未脱敏凭据')
        runtime=attempt['runtime']
        require(runtime and runtime['prepared_ms']>=runtime['preparation_wait_ms']+runtime['checkout_ms']
            and runtime['warm_hit']==(count==2),'原生冷、热准备阶段无有效耗时')
        if count==1:
            require(runtime['worker_start_ms'] is not None,'冷启动计时缺失')
            observed_pid=runtime['worker_pid']
        else:
            require(runtime['worker_start_ms'] is None and runtime['worker_pid']==observed_pid,'热进程记录错误')
        wire=Upstream.calls[-1]['body']['request']['contents']
        parts=[part for message in wire for part in message.get('parts',[])]
        photos=[part['inlineData'] for part in parts if 'inlineData' in part]
        require([(part['mimeType'],part['data']) for part in photos]==[('image/png',historical),('image/png',current)],
            '上游未收到对应历史和当前轮的原始 PNG')
        owners=[message for message in wire if any('inlineData' in part for part in message.get('parts',[]))]
        require(len(owners)==2 and all(message['role']=='user' for message in owners)
            and any('历史图' in part.get('text','') for part in owners[0]['parts']), '图片的原用户轮次丢失')
        tool_results=[part['functionResponse'] for part in parts if 'functionResponse' in part]
        require(len(tool_results)==76 and all(part['name']=='synthetic_lookup' for part in tool_results),
            '旧格式 76 组工具结果未以真实工具名提交：'+str(len(tool_results)))
        signatures=[part.get('thoughtSignature','') for part in parts if 'functionCall' in part]
        require(len(signatures)==76 and all(base64.b64decode(value,altchars=b'-_',validate=True)==b'\xfb\xff'
            for value in signatures),'出站工具历史的签名字节发生变化')

    count=len(Upstream.calls)
    invalid_image={'contents':[{'parts':[{'inlineData':{'mimeType':'image/png','data':'aW52YWxpZA=='}}]}]}
    corrupted=bytearray(base64.b64decode(current));corrupted[-1]^=1
    corrupt_png={'contents':[{'parts':[{'inlineData':{'mimeType':'image/png',
        'data':base64.urlsafe_b64encode(corrupted).decode('ascii')}}]}]}
    invalid_tool=copy.deepcopy(body)
    invalid_tool['contents'][4]['parts'][0]['functionResponse']['name']='call_1'
    for value,request_body,reason in ((True,invalid_image,'AGY_INVALID_PNG'),(True,corrupt_png,'AGY_INVALID_PNG'),
            (True,invalid_tool,'AGY_TOOL_RESULT_MISMATCH'),(None,body,'AGY_PNG_CAPABILITY_UNKNOWN'),
            (False,body,'AGY_PNG_UNSUPPORTED')):
        set_support(value)
        status,raw=request(base+'streamGenerateContent?alt=sse',request_body)
        error=json.loads(raw)['error']
        require(status==400 and error['details'][0]['reason']==reason,'公开错误分类不符：'+str(error))
        wait_idle()
    require(len(Upstream.calls)==count==2,'拒绝请求触发了额外模型提交')
    set_support(True)
    tool={'contents':[{'role':'user','parts':[{'text':'TLS_SYNTHETIC_TOOL'}]}],
        'tools':[{'functionDeclarations':[{'name':'synthetic_tool','parameters':{'type':'OBJECT',
            'properties':{'x':{'type':'INTEGER'}}}}]}]}
    status,raw=request(base+'generateContent',tool)
    require(status==200,'真实工具首轮失败：'+str(status)+' '+raw.decode()[:350])
    history=tool['contents']+[json.loads(raw)['candidates'][0]['content']]
    result={'functionResponse':{'name':'call_'+('a1b2'*8),'response':{'value':'TLS_SYNTHETIC_RESULT'}}}
    invalid_live={**tool,'contents':history+[{'role':'user','parts':[result,*invalid_image['contents'][0]['parts']]}]}
    status,raw=request(base+'generateContent',invalid_live)
    detail=json.loads(raw)['error']
    require(status==400 and detail['details'][0]['reason']=='AGY_INVALID_PNG'
        and detail['details'][1]['fieldViolations'][0]['field']=='contents[2].parts[1].inlineData',
        '原工具续轮缺少 PNG 拒绝位置：'+str(detail))
    require(len(Upstream.calls)==3,'坏图触发模型提交')
    valid_live={**tool,'contents':history+[{'role':'user','parts':[result,*last['parts']]}]}
    status,raw=request(base+'generateContent',valid_live)
    require(status==200,'修正 PNG 后原工具轮未能完成：'+str(status)+' '+raw.decode()[:350])
    wait_idle()
    parts=[part for message in Upstream.calls[-1]['body']['request']['contents'] for part in message['parts']]
    require(any(part.get('inlineData',{}).get('data')==current for part in parts)
        and any(part.get('functionResponse',{}).get('name')=='synthetic_tool' for part in parts),
        '原工具续轮缺少 PNG 或工具结果')
    require(request(base+'generateContent',valid_live)==(status,raw) and len(Upstream.calls)==4,'重复 PNG 回填产生额外模型提交或响应变化')

    from PIL import Image

    first=Image.new('RGB',(16,16),(255,0,0));second=Image.new('RGB',(16,16),(0,0,255))
    gif=io.BytesIO();first.save(gif,format='GIF',save_all=True,append_images=[second],duration=100,disposal=2)
    jpeg=io.BytesIO();first.save(jpeg,format='JPEG')
    sound=io.BytesIO()
    with wave.open(sound,'wb') as writer:
        writer.setnchannels(1);writer.setsampwidth(2);writer.setframerate(8000);writer.writeframes(b'\0\1'*160)
    media_parts=[{'inlineData':{'mimeType':kind,'data':base64.b64encode(blob.getvalue()).decode()}}
        for kind,blob in [('image/jpeg',jpeg),('image/gif',gif),('audio/wav',sound)]]
    attached={'contents':[{'role':'user','parts':[{'text':'带媒体输入'},*media_parts]}]}
    def save_capabilities(gif_allowed):
        capabilities={'model_mappings':{MODEL:'MODEL_PLACEHOLDER_M36'},'media_inputs':{MODEL:{'image/png':True,
            'image/jpeg':True,'image/gif':gif_allowed,'audio/wav':True,'video/mp4':False}}}
        with database:database.execute('UPDATE accounts SET usage_data=? WHERE id=1',(json.dumps({'capabilities':capabilities}),))
    def native_media():
        messages=Upstream.calls[-1]['body']['request']['contents']
        return [part['inlineData'] for message in messages for part in message['parts'] if 'inlineData' in part]

    save_capabilities(True)
    status,raw=request('/admin/accounts/1',admin=True)
    require(status==200 and json.loads(raw)['agy_gif_frames_enabled'] is False,'旧账号 GIF 开关缺省值错误')
    require(request(base+'generateContent',attached)[0]==200,'关闭开关时媒体原样请求失败')
    wait_idle()
    require(native_media()==[part['inlineData'] for part in media_parts],'JPEG、GIF 或 WAV 原始字节丢失')
    status,raw=request('/admin/accounts/1',{'agy_gif_frames_enabled':True},admin=True)
    require(status==200 and json.loads(raw)['agy_gif_frames_enabled'] is True,'账号 GIF 开关保存失败')
    save_capabilities(False)
    require(request(base+'generateContent',attached)[0]==200,'已启用转换时 GIF 未按 PNG 能力准入')
    wait_idle()
    sent=native_media()
    require([item['mimeType'] for item in sent]==['image/jpeg','image/png','image/png','audio/wav'],'转换顺序或媒体 MIME 错误')
    require(sent[0]==media_parts[0]['inlineData'] and sent[-1]==media_parts[-1]['inlineData'],'混合媒体转发字节变化')
    for frame,expected in zip(sent[1:3],[(255,0,0),(0,0,255)]):
        with Image.open(io.BytesIO(base64.b64decode(frame['data']))) as observed:
            require(observed.convert('RGB').getpixel((0,0))==expected,'GIF 抽帧颜色或顺序错误')
    rejected={'contents':[{'parts':[{'inlineData':{'mimeType':'video/mp4','data':'aW52YWxpZA=='}}]}]}
    status,raw=request(base+'generateContent',rejected)
    require(status==400 and json.loads(raw)['error']['details'][0]['reason']=='AGY_MEDIA_UNSUPPORTED'
        and len(Upstream.calls)==6,'型号明确拒绝媒体后仍有模型提交')

    status,raw=request(base+'generateContent',tool)
    require(status==200,'GIF 工具首轮失败')
    history=tool['contents']+[json.loads(raw)['candidates'][0]['content']]
    damaged_gif=base64.b64encode(gif.getvalue()[:-8]+b';').decode()
    bad_gif={'inlineData':{'mimeType':'image/gif','data':damaged_gif}}
    invalid_live={**tool,'contents':history+[{'role':'user','parts':[result,bad_gif]}]}
    status,raw=request(base+'generateContent',invalid_live)
    require(status==400 and json.loads(raw)['error']['details'][0]['reason']=='AGY_INVALID_MEDIA'
        and len(Upstream.calls)==7,'坏 GIF 提交或错误分类异常')
    valid_live={**tool,'contents':history+[{'role':'user','parts':[result,media_parts[1]]}]}
    status,raw=request(base+'generateContent',valid_live)
    require(status==200,'修正 GIF 后原工具轮未能完成')
    wait_idle()
    require(native_media()==sent[1:3] and len(Upstream.calls)==8,'工具续轮的 GIF 转换结果错误')
    require(request(base+'generateContent',valid_live)==(status,raw) and len(Upstream.calls)==8,'重复 GIF 回填产生额外模型提交或响应变化')

    invalid_config={'contents':[{'parts':[{'text':'合成拒绝诊断'}]}],'generationConfig':{'topK':10}}
    status,raw=request(base+'generateContent',invalid_config)
    error=json.loads(raw)['error']
    require(status==400 and error['details'][0]['reason']=='AGY_UNSUPPORTED_INPUT'
        and error['details'][1]['fieldViolations'][0]['field']=='generationConfig.topK',
        '原生拒绝未返回生成配置字段')
    require(len(Upstream.calls)==8,'无效生成配置触发了额外模型提交')

    until=time.monotonic()+10
    while True:
        status,raw=request('/admin/request-diagnostics?platform=antigravity&entry_protocol=gemini&page_size=50',admin=True)
        require(status==200,'请求诊断查询失败')
        rows=json.loads(raw)['items']
        rejected=next((row for row in rows if row['context'].get('input_rejection_reason')=='AGY_UNSUPPORTED_INPUT'
            and row['finished_at']),None)
        if rejected:break
        require(time.monotonic()<until,'请求诊断落账条数不足');time.sleep(.1)
    reasons={row['context'].get('input_rejection_reason') for row in rows}
    require({'AGY_INVALID_PNG','AGY_TOOL_RESULT_MISMATCH','AGY_PNG_CAPABILITY_UNKNOWN','AGY_PNG_UNSUPPORTED'}<=reasons,
        '根请求缺少受控输入拒绝分类')
    require(rejected['context']['input_rejection_field']=='generationConfig.topK','根诊断缺少生成配置字段')
    verify_rejected_snapshot(request,rejected['request_id'],rejected['last_attempt']['attempt_id'],
        'agy_ingress',invalid_config)
    return {'passed':True,'network':'none','real_model_submissions':0,'synthetic_native_model_submissions':len(Upstream.calls),
        'legacy_tool_results_per_request':76,'outbound_pngs_per_history_request':2,'live_tool_retry':True,
        'diagnostic_requests':len(rows),'account_gif_switch':True,'original_jpeg_and_wav':True,'live_gif_retry':True,
        'agy_rejected_ingress':True}


def verify_rejected_snapshot(request, request_id, attempt_id, stage, body=None):
    """从管理 API 校验实际入站证据。@param request HTTP 入口。@param request_id 根请求。@param attempt_id 快照绑定。@param stage 预期阶段。@param body 可选的预期脱敏正文。@return 快照。"""
    until=time.monotonic()+10
    while True:
        status,raw=request(f'/admin/request-diagnostics/{request_id}/captures/{attempt_id}',admin=True)
        require(status==200,'拒绝入站管理接口返回 '+str(status))
        value=json.loads(raw)
        if value['state']=='saved':break
        require(time.monotonic()<until,'拒绝入站快照尚未保存：'+value['state']);time.sleep(.1)
    snapshot=value['snapshot']
    require(snapshot['stage']==stage and [item['stage'] for item in snapshot['stages']]==['ingress'],
        '拒绝快照包含未实际发生的阶段')
    require('synthetic-key' not in snapshot['ingress']['body']
        and 'synthetic-key' not in json.dumps(snapshot['ingress']['headers']), '入口密钥未脱敏')
    if body is not None:
        require(json.loads(snapshot['ingress']['body'])==body,'拒绝快照未保存预期正文')
    return snapshot


def verify_gateway_rejections(request):
    """校验 Claude Code 及其准入策略的本地拒绝。@param request HTTP 入口。@return 已验证状态码。"""
    body={'model':'claude-sonnet-4-6','max_tokens':32,'messages':[
        {'role':'user','content':'合成请求'},{'role':'assistant','content':'合成预填'}]}
    require(request('/admin/settings',{'intercept_assistant_prefill_enabled':'true',
        'intercept_assistant_prefill_models':body['model'],'allowed_user_agents':''},admin=True)[0]==200,
        '测试预填拦截设置失败')
    for expected,stage in ((400,'request_policy'),(403,'access_policy')):
        if expected==403:
            require(request('/admin/settings',{'allowed_user_agents':'synthetic-only*'},admin=True)[0]==200,
                '测试准入策略设置失败')
        status,_=request('/v1/messages',body)
        require(status==expected,'本地拒绝状态错误：'+str(status))
        until=time.monotonic()+10
        while True:
            status,raw=request('/admin/request-diagnostics?page_size=50',admin=True)
            require(status==200,'本地拒绝诊断查询失败')
            row=next((row for row in json.loads(raw)['items'] if row['error_stage']==stage and row['finished_at']),None)
            if row:break
            require(time.monotonic()<until,'本地拒绝尚未入账：'+stage);time.sleep(.1)
        require(row['attempt_count']==0 and row['native_rejection']['capture_id']==row['request_id'],
            '本地拒绝未绑定到根请求')
        verify_rejected_snapshot(request,row['request_id'],row['request_id'],'ingress_rejected',body)
    return [400,403]


def verify_rejection_body_modes(request, request_ids, base):
    """用同一组真实入口验证完整、预览和摘要。@param request HTTP 入口。@param request_ids 入口关联 ID。@param base Gemini 模型路径。@return 验证的平台。"""
    size=7*1024*1024
    filler='x'*size
    agy={'contents':[{'parts':[{'text':filler}]}],
        'generationConfig':{'responseModalities':['IMAGE']},'toolConfig':{'private_secret':{'value':'synthetic-private'}}}
    expected_agy={**agy,'toolConfig':{'private_secret':'[REDACTED]'}}
    cc={'model':'claude-sonnet-4-6','max_tokens':32,'messages':[{'role':'user','content':filler},
        {'role':'assistant','content':'synthetic-key'}]}
    expected_cc={**cc,'messages':[cc['messages'][0],{'role':'assistant','content':'[REDACTED]'}]}
    calls=len(Upstream.calls)
    require(request('/admin/settings',{'request_diagnostics_log_mode':'info',
        'request_diagnostics_rejected_body':'invalid'},admin=True)[0]==400,'非法正文设置未拒绝')
    status,raw=request('/admin/settings',admin=True)
    settings=json.loads(raw)
    require(status==200 and settings['request_diagnostics_rejected_body']=='preview'
        and settings['request_diagnostics_log_mode']=='debug','非法保存改变了已生效设置')
    for mode,expected_setting in [('debug','full'),('debug','preview'),('info','full')]:
        require(request('/admin/settings',{'request_diagnostics_log_mode':mode,
            'request_diagnostics_rejected_body':expected_setting},admin=True)[0]==200,'诊断设置保存失败')
        status,raw=request('/admin/settings',admin=True)
        require(status==200 and json.loads(raw)['request_diagnostics_rejected_body']==expected_setting,'读取到的正文设置与保存不符')
        for path,body,expected_status,expected in [(base+'generateContent',agy,400,expected_agy),('/v1/messages',cc,403,expected_cc)]:
            if mode=='info' and path=='/v1/messages':
                # 摘要模式的准入拒绝可在客户端传完正文前关闭连接。
                body={**cc,'messages':[{'role':'user','content':'合成请求'},cc['messages'][1]]}
            status,_=request(path,body)
            require(status==expected_status,'本地拒绝的 HTTP 状态发生变化：'+str(status))
            request_id=request_ids[-1]
            until=time.monotonic()+10
            while True:
                status,raw=request(f'/admin/request-diagnostics/{request_id}',admin=True)
                detail=json.loads(raw)
                if status==200 and detail['request']['finished_at']:break
                require(time.monotonic()<until,'诊断尚未入账');time.sleep(.1)
            row=detail['request'];rejected=row.get('native_rejection')
            require(row['log_mode']==mode,'未记录请求入口冻结的模式')
            if mode=='info':
                require(not rejected,'摘要模式产生了拒绝正文')
                continue
            full=expected_setting=='full'
            gateway_archive=full or path=='/v1/messages'
            capture_id=rejected['capture_id'] if gateway_archive else detail['attempts'][-1]['attempt_id']
            require(not gateway_archive or capture_id==request_id,'网关入站证据未绑定到同一根请求')
            snapshot=verify_rejected_snapshot(request,request_id,capture_id,
                'ingress_rejected' if gateway_archive else 'agy_ingress',expected if full else None)
            preview=snapshot['ingress']
            require(preview['body_truncated']!=full and preview['original_body_bytes']>size,'正文采集大小或完整状态错误')
    require(len(Upstream.calls)==calls,'诊断模式切换产生了额外上游调用')
    return ['antigravity','claude_code']


def verify_egress_body_modes(request, request_ids, wait_idle, base):
    """用真实出站验证完整、预览和摘要。@param request HTTP 入口。@param request_ids 入口关联 ID。@param wait_idle 原生排空。@param base Gemini 模型路径。@return 验证的采集来源。"""
    from PIL import Image

    def image(side, seed):
        # 原生运行时会缩减长纯文本，使用真实 PNG 保留足够大的出站字节。
        raw=io.BytesIO()
        Image.frombytes('RGB',(side,side),random.Random(seed).randbytes(side*side*3)).save(raw,format='PNG')
        return {'inlineData':{'mimeType':'image/png','data':base64.b64encode(raw.getvalue()).decode()}}

    marker={'text':'合成完整正文 synthetic-at-1'}
    body={'contents':[{'parts':[marker,image(700,1)]}]}
    large={'contents':[{'parts':[marker,image(1040,2),image(1040,3)]}]}
    adapted={**body,'safetySettings':[{'category':'HARM_CATEGORY_HARASSMENT','threshold':'BLOCK_MEDIUM_AND_ABOVE'}]}
    sources=[]
    for mode,setting,payload,source in [('debug','preview',body,'agy_native_tls'),
            ('debug','full',large,'agy_native_tls'),('debug','full',adapted,'agy_http_transport'),
            ('info','full',body,None)]:
        require(request('/admin/settings',{'request_diagnostics_log_mode':mode,
            'request_diagnostics_rejected_body':setting},admin=True)[0]==200,'出站设置保存失败')
        count=len(Upstream.calls)
        status,raw=request(base+'generateContent',payload)
        require(status==200,'大正文实际出站失败：'+str(status)+' '+raw.decode()[:240])
        wait_idle()
        require(len(Upstream.calls)==count+1,'正文策略改变模型实际提交次数')
        rid=request_ids[-1]
        deadline=time.monotonic()+10
        while True:
            status,raw=request('/admin/request-diagnostics/'+rid,admin=True)
            if status==200 and (attempts:=json.loads(raw)['attempts']):
                status,raw=request(f'/admin/request-diagnostics/{rid}/captures/{attempts[-1]["attempt_id"]}',admin=True)
                if status==200:
                    capture=json.loads(raw)
                    if mode=='info' or (capture.get('snapshot') or {}).get('wire_final'):break
            require(time.monotonic()<deadline,'大正文出站快照缺失');time.sleep(.1)
        if mode=='info':
            require(attempts[-1]['log_mode']=='info' and capture['state'] in ('summary','disabled')
                and 'snapshot' not in capture,'摘要模式仍发布出站正文')
            continue
        snapshot=capture['snapshot'];wire=snapshot['wire_final']
        require(wire['source']==source and wire['complete'] and wire['original_body_sha256']==Upstream.calls[-1]['entity_sha256'],
            '大正文采集来源或哈希不符')
        stage=next(stage for stage in snapshot['stages'] if stage['stage']=='wire_final')
        if setting=='full':
            require(not wire['body_truncated'] and stage['status']=='complete' and '合成完整正文 [redacted]' in wire['body']
                and 'synthetic-at-1' not in wire['body'],'完整模式缺少尾部或泄露凭据')
            parts=[part for content in json.loads(wire['body'])['request']['contents'] for part in content['parts']]
            require([part['inlineData'] for part in parts if 'inlineData' in part]
                ==[part['inlineData'] for part in payload['contents'][0]['parts'] if 'inlineData' in part], '出站图片数据不完整')
            require(len(wire['body'].encode())>(8 if payload is large else 1)*1024*1024,'测试未覆盖读写预算边界')
            sources.append(source)
        else:
            require(wire['body_truncated'] and stage['status']=='truncated' and wire['original_body_bytes']>1024*1024,
                '预览模式没有按原预算标记截断')
    return sources


def verify_native_safety(request, request_ids, wait_idle, base):
    """核对原生 AGY 组装、逐类阈值出站及回到普通路径。@param request HTTP 入口。@param request_ids 入口关联ID。@param wait_idle 原生排空。@param base 模型路径。@return 校验范围。"""
    require(request('/admin/settings',{'request_diagnostics_log_mode':'debug'},admin=True)[0]==200,
        '测试安全阈值日志设置失败')
    Upstream.model_catalog_host='daily-cloudcode-pa.googleapis.com'
    rules=[{'category':category,'threshold':'BLOCK_MEDIUM_AND_ABOVE'} for category in (
        'HARM_CATEGORY_HARASSMENT','HARM_CATEGORY_HATE_SPEECH',
        'HARM_CATEGORY_SEXUALLY_EXPLICIT','HARM_CATEGORY_DANGEROUS_CONTENT')]
    body={'contents':[{'parts':[{'text':'合成安全阈值测试'}]}],
        'generationConfig':{'responseModalities':['TEXT']}}
    count=len(Upstream.calls)
    with_safety={**body,'safetySettings':rules}
    def capture_for(request_id):
        """等待同次实际出站采集。@param request_id 根请求标识。@return 采集快照。"""
        end=time.monotonic()+10
        while True:
            detail_status,detail=request('/admin/request-diagnostics/'+request_id,admin=True)
            if detail_status==200 and (attempts:=json.loads(detail)['attempts']):
                capture_status,capture=request(f'/admin/request-diagnostics/{request_id}/captures/{attempts[-1]["attempt_id"]}',admin=True)
                if capture_status==200 and (snapshot:=json.loads(capture).get('snapshot')) and 'wire_final' in snapshot:
                    return snapshot
            require(time.monotonic()<end,'实际出站快照尚未保存');time.sleep(.1)

    for operation in ('generateContent','streamGenerateContent?alt=sse'):
        status,raw=request(base+operation,with_safety)
        require(status==200,'逐类安全阈值未通过原生请求：'+str(status)+' '+raw.decode()[:240])
        wait_idle()
        count+=1
        require(len(Upstream.calls)==count,'原生安全阈值请求发生重放或缺少出站')
        upstream=Upstream.calls[-1]
        require(upstream['path']=='/v1internal:streamGenerateContent?alt=sse'
            and upstream['authorization']=='Bearer synthetic-at-1'
            and upstream['body']['request']['safetySettings']==rules,
            '上游未收到同账号和完整安全规则')
        require('本地TLS回复'.encode() in raw and b'usageMetadata' in raw,'原生响应或用量丢失')
        snapshot=capture_for(request_ids[-1])
        wire=snapshot['wire_final']
        require(wire['complete'] and wire['http_status']==200
            and wire['original_body_sha256']==upstream['entity_sha256'], '出站摘要与真实接收实体不符')
        require('synthetic-at-1' not in json.dumps(wire)
            and json.loads(wire['body'])['request']['safetySettings']==rules, '出站捕获缺少阈值或访问凭据未脱敏')
        actions=snapshot['header_policy']['decisions']
        require(any(row['name']=='x-synthetic-ingress' and row['action']=='drop' for row in actions)
            and any(row['name']=='host' and row['action']=='runtime' for row in actions)
            and any(row['name']=='user-agent' and row['action']=='keep' for row in actions), '逐头处理记录缺失')
    status,_=request(base+'generateContent',{**body,'safetySettings':[rules[0],rules[0]]})
    require(status==400 and len(Upstream.calls)==count,'重复类别触发了出站')
    status,_=request(base+'generateContent',body)
    wait_idle()
    require(status==200 and len(Upstream.calls)==count+1
        and 'safetySettings' not in Upstream.calls[-1]['body']['request'],'普通请求继承了前一请求的安全规则')
    native=Upstream.calls[-1]
    adapted=Upstream.calls[count-1]
    require(adapted['request_header_names']==native['request_header_names']
        and adapted['request_headers']==native['request_headers'],
        '模型请求头或实际目标与原生请求不一致')
    require(adapted['proxy_headers']==native['proxy_headers'],'HTTP 代理握手头与原生请求不一致')
    truncated={**with_safety,'contents':[{'parts':[{'text':'TLS_SYNTHETIC_TRUNCATED'}]}]}
    status,_=request(base+'generateContent',truncated)
    wait_idle()
    require(status==503 and len(Upstream.calls)==count+2,'阈值请求截断时返回成功或产生额外提交')
    failed={**with_safety,'contents':[{'parts':[{'text':'TLS_SYNTHETIC_UPSTREAM_UNAVAILABLE'}]}]}
    status,_=request(base+'generateContent',failed)
    wait_idle()
    require(status==503 and len(Upstream.calls)==count+3,'上游拒绝后发生重复提交或错误映射')
    wire=capture_for(request_ids[-1])['wire_final']
    require(wire['http_status']==503 and wire['original_body_sha256']==Upstream.calls[-1]['entity_sha256'],
        '失败请求未保留同次实际出站和上游状态')
    quota={**with_safety,'contents':[{'parts':[{'text':'TLS_SYNTHETIC_UPSTREAM_QUOTA'}]}]}
    for occurrence,operation in enumerate(('generateContent','streamGenerateContent?alt=sse'),1):
        if occurrence==2:
            require(request('/admin/settings',{'request_diagnostics_log_mode':'info'},admin=True)[0]==200,
                '切换摘要日志模式失败')
        status,raw=request(base+operation,quota)
        wait_idle()
        error=json.loads(raw)['error']
        require(status==429 and error['code']==429 and error['status']=='RESOURCE_EXHAUSTED'
            and 'private synthetic detail' not in error['message'] and len(Upstream.calls)==count+3+occurrence,
            '上游限流错误未准确返回或发生重复提交')
        rid=request_ids[-1]
        status,raw=request('/admin/request-diagnostics/'+rid,admin=True)
        require(status==200 and json.loads(raw)['attempts'][-1]['error_type']=='RESOURCE_EXHAUSTED',
            '诊断记录未区分上游限流')
    late={**body,'contents':[{'parts':[{'text':'TLS_SYNTHETIC_CAPACITY_AFTER_OUTPUT'}]}]}
    status,raw=request(base+'streamGenerateContent?alt=sse',late)
    wait_idle()
    frames=[json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith('data: ')]
    require(status==200 and len(frames)==2 and 'candidates' in frames[0]
        and frames[-1]['error']['code']==429 and frames[-1]['error']['status']=='RESOURCE_EXHAUSTED'
        and 'private synthetic detail' not in frames[-1]['error']['message'] and len(Upstream.calls)==count+6,
        '已返回首帧的 SSE 未保留实际限流错误')
    account_safety=verify_native_account_safety(request,request_ids,wait_idle,base,with_safety)
    before=len(Upstream.calls)
    broken_tool={'contents':[{'parts':[{'text':'TLS_SYNTHETIC_TOOL_THEN_ERROR'}]}],
        'tools':[{'functionDeclarations':[{'name':'synthetic_tool','parameters':{'type':'OBJECT',
            'properties':{'x':{'type':'INTEGER'}}}}]}]}
    status,raw=request(base+'streamGenerateContent?alt=sse',broken_tool)
    wait_idle()
    require(status==503 and 'functionCall' not in raw.decode() and len(Upstream.calls)==before+1,
        '原生失败前的调用泄漏到客户端，或触发重复模型发送')
    return {'thresholds':len(rules),'native_streaming':True,'ordinary_request_restored':True,
        'truncated_rejected':True,'upstream_host':adapted['request_headers']['host'],'request_headers_preserved':True,
        'wire_capture_matches_upstream':True,'header_policy':True,'upstream_503_observed':True,
        'quota_429_preserved':True,'quota_after_first_output':True,'account_native_safety':account_safety,
        'unowned_tool_call_withheld':True}


def verify_native_account_safety(request, request_ids, wait_idle, base, body):
    """通过账号接口验证开关与实际模型出站。@param request HTTP 入口。@param request_ids 公共请求标识。@param wait_idle 原生排空。@param base 模型路径。@param body 带逐类阈值的请求。@return 开关验证通过。"""
    path='/admin/accounts/1'
    key='agy_disable_safety_filtering'
    status,raw=request(path,admin=True)
    require(status==200 and json.loads(raw)[key] is False,'历史账户默认关闭')
    require(request(path,{key:'true'},admin=True)[0]==400,'账号开关接受了无效类型')
    require(request('/admin/settings',{'request_diagnostics_log_mode':'debug'},admin=True)[0]==200,
        '启用账号开关验证采集失败')
    # 同一模型的已有原生布尔路径提供实际出站基线。
    native_only={**body,'safetySettings':[{**rule,'threshold':'OFF'} for rule in body['safetySettings']]}
    require(request(base+'generateContent',native_only)[0]==200,'原生安全开关基线失败')
    wait_idle()
    native_rules=Upstream.calls[-1]['body']['request'].get('safetySettings')
    count=len(Upstream.calls)
    no_thresholds={name:value for name,value in body.items() if name!='safetySettings'}
    for enabled,cases in ((True,(body,no_thresholds)),(False,(body,))):
        status,raw=request(path,{key:enabled},admin=True)
        require(status==200 and json.loads(raw)[key] is enabled,'账号开关写入失败')
        status,raw=request(path,admin=True)
        require(status==200 and json.loads(raw)[key] is enabled,'账号开关读取失败')
        for payload in cases:
            status,raw=request(base+'generateContent',payload)
            require(status==200,'账号开关后的模型请求失败：'+str(status)+' '+raw.decode()[:240])
            wait_idle()
            count+=1
            require(len(Upstream.calls)==count,'账号开关产生了额外模型调用')
            sent=Upstream.calls[-1]['body']['request'].get('safetySettings')
            if enabled:
                require(sent==native_rules and sent!=body['safetySettings'],
                    '账号开关启用时实际出站偏离原生处理')
                rid=request_ids[-1]
                end=time.monotonic()+10
                while True:
                    status,raw=request('/admin/request-diagnostics/'+rid,admin=True)
                    if status==200 and (attempts:=json.loads(raw)['attempts']):
                        capture=f'/admin/request-diagnostics/{rid}/captures/{attempts[-1]["attempt_id"]}'
                        status,raw=request(capture,admin=True)
                        if status==200 and (snapshot:=json.loads(raw).get('snapshot')) and snapshot.get('stage')=='agy_prepared':
                            break
                    require(time.monotonic()<end,'账号开关的原生提交回执未就绪');time.sleep(.1)
                prepared=json.loads(snapshot['body'])
                require(prepared['cascadeConfig']['plannerConfig']['completionConfigOverride']['disableSafetyFiltering'] is True
                    and (snapshot.get('wire_final') or {}).get('source')!='agy_http_transport','账号开关缺少原生布尔值或进入出站改写')
            else:
                require(sent==body['safetySettings'],'关闭开关后未恢复客户端逐类阈值')
    return True


def verify_kernel_selection(request, wait_idle, base):
    """用真实内核验证切换、原生工作进程换代和恢复。@param request Gemini 入口。@param wait_idle 实际排空。@param base 模型入口。@return 验证摘要。"""
    configuration_path = Path('/state/sender.json')
    configuration = json.loads(configuration_path.read_bytes())
    original = configuration['agy'].copy()
    target = os.environ['AGY_TEST_SWITCH_KERNEL']

    body = {'contents': [{'role': 'user', 'parts': [{'text': 'TLS_SYNTHETIC_TEXT'}]}]}
    def check(native, uses_candidate):
        configuration['agy'] = native
        staged = configuration_path.with_suffix('.tmp')
        staged.write_text(json.dumps(configuration))
        staged.replace(configuration_path)
        status, raw = request(base + 'generateContent', body)
        require(status == 200, '切换后请求失败：' + str(status) + ' ' + raw.decode()[:350])
        wait_idle()
        wire = Upstream.calls[-1]['body']['request']['contents']
        require(('TLS_SYNTHETIC_CANDIDATE' in json.dumps(wire)) == uses_candidate, '实际 worker 没有使用所选映射')
        query = Request('http://127.0.0.1:8091/internal/status', headers={'authorization': 'Bearer ' + SECRET})
        with urlopen(query, timeout=5) as response:
            state = json.load(response)['agy']
        require(state['module_root'] == native['module_root'], '进程内核来源报告不一致')
        return state['processes'][0]['native']['pid']

    first = check(original, False)
    # 使用与线上候选相同的摘要层级，覆盖监督器与 worker 共用的 Unix 端点长度。
    second = check({**original, 'module_root': '/run/v3/agy-kernels/' + target,
                    'work_root': '/native/agy/kernels/' + target}, True)
    third = check(original, False)
    require(len({first, second, third}) == 3 and len(Upstream.calls) == 3, '未完成独立进程换代及单次提交')
    return {'passed': True, 'candidate_wire_observed': True, 'original_registration_restored': True,
        'distinct_native_processes': 3, 'synthetic_submissions': len(Upstream.calls)}


def verify_tool_deadlines(request, wait_idle, base):
    """验证单个工具在生成期限之后仍能回填。@param request 网关入口。@param wait_idle 原生排空。@param base 模型路径。@return 实际轮数和耗时。"""
    body={'contents':[{'role':'user','parts':[{'text':'TLS_SYNTHETIC_LONG_TOOL_CHAIN'}]}],
        'tools':[{'functionDeclarations':[{'name':'synthetic_tool','parameters':{'type':'OBJECT',
            'properties':{'x':{'type':'INTEGER'}}}}]}]}
    started=time.monotonic()
    tool_wait_seconds=0
    for round_number in range(6):
        streaming=round_number%2==0
        operation='streamGenerateContent?alt=sse' if streaming else 'generateContent'
        status,raw=request(base+operation,body)
        require(status==200,'工具链第 '+str(round_number+1)+' 轮失败 '+str(status)+' '+raw.decode()[:200])
        frames=[json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith('data: ')] if streaming else [json.loads(raw)]
        parts=[part for frame in frames for candidate in frame.get('candidates',[])
            for part in candidate.get('content',{}).get('parts',[]) if 'functionCall' in part]
        require(len(parts)==1,'工具轮缺少唯一回填对象')
        call=parts[0]['functionCall']
        result={'name':call['name'],'response':{'value':round_number+1}}
        if 'id' in call:result['id']=call['id']
        body['contents'].extend([{'role':'model','parts':parts},
            {'role':'user','parts':[{'functionResponse':result}]}])
        if round_number==1:
            # 等待超过生成预算。已交付的响应到期，下一轮工具仍能正常回填。
            expired={**body,'contents':body['contents'][:-2]}
            delivered=time.monotonic()
            time.sleep(125)
            tool_wait_seconds=round(time.monotonic()-delivered,2)
            status,raw=request(base+operation,expired)
            require(status==410 and '原工具回填响应已过期'.encode() in raw and len(Upstream.calls)==2,
                '响应回收后缺少提交回执或产生了新模型提交')
    status,raw=request(base+'generateContent',body)
    wait_idle()
    require(status==200 and '本地TLS回复'.encode() in raw and len(Upstream.calls)==7,
        '跨首轮截止的工具结果未完成或触发了额外模型调用')
    require(request(base+'generateContent',body)==(status,raw) and len(Upstream.calls)==7,
        '长工具链重试产生额外模型调用或响应变化')
    return {'passed':True,'tool_rounds':6,'model_calls':7,'tool_wait_seconds':tool_wait_seconds,
        'expired_replay_status':410,'elapsed_seconds':round(time.monotonic()-started,2)}


def verify_parallel_tool_turn(parts, id_mode, expected_count):
    """从一轮流式调用构造客户端回填。@param parts 模型输出。@param id_mode 回填 ID 的表示。@param expected_count 预期调用数。@return 用户回填。"""
    calls=[part['functionCall'] for part in parts]
    require(len(calls)==expected_count and len({call['id'] for call in calls})==expected_count,
        '首条工具 SSE 缺少完整调用或独立 ID')
    require([part.get('thoughtSignature') for part in parts]==['c3ludGhldGljLXNpZw==']+[None]*(expected_count-1),
        '聚合改变了调用签名的归属')
    replies=[{'functionResponse':{'name':call['name'],'response':{'value':call['args']['x']}}}
        for call in calls]
    if id_mode=='explicit':
        for call, reply in zip(calls, replies):
            reply['functionResponse']['id']=call['id']
        replies.reverse()
    else:
        if id_mode=='mixed':
            # 先回填第二个同名调用，并仅在第一个调用的结果上保留真实 ID。
            require(calls[0]['name']==calls[1]['name'],'混合回填需要两个同名调用')
            replies[0]['functionResponse']['id']=calls[0]['id']
            replies[0],replies[1]=replies[1],replies[0]
        for call, reply in zip(calls,replies):
            # AstrBot 省略专用 ID 字段，并可能把 ID 放进结果名称。
            if id_mode=='alias':reply['functionResponse']['name']=call['id']
            del call['id']
    return replies


def verify_parallel_tool_mapping(expected_count):
    """核对真实出站中全部工具参数和对应结果。@param expected_count 历史调用数。@return 无。"""
    submitted_parts=[part for message in Upstream.calls[-1]['body']['request']['contents']
        for part in message['parts']]
    submitted_calls={part['functionCall']['id']:part['functionCall']['args']['x']
        for part in submitted_parts if 'functionCall' in part}
    submitted_results={part['functionResponse']['id']:part['functionResponse']['response']['value']
        for part in submitted_parts if 'functionResponse' in part}
    require(len(submitted_calls)==expected_count and submitted_results==submitted_calls,
        '续轮出站交换或遗漏了同名工具结果')


def verify_closed_tool_history(request, wait_idle, base):
    """核对真实原版收到的历史与新问题。@param request 公共入口。@param wait_idle 排空。@param base 模型路径。@return 归属未知的旧历史。"""
    for names, aliases, recoverable in [(('synthetic_lookup',), ('A1CdEfGh',), True),
            (('synthetic_lookup',), ('AbCdEfGh',), False),
            (('synthetic_lookup', 'synthetic_tool', 'synthetic_lookup'), ('call_80', 'call_60', 'call_70'), False)]:
        calls = [{'functionCall': {'name': name, 'args': {'x': i}}} for i, name in enumerate(names)]
        replies = [{'functionResponse': {'name': alias, 'response': {'value': 'historical-' + alias}}} for alias in aliases]
        history = [{'role': 'user', 'parts': [{'text': '旧问题'}]},
            {'role': 'model', 'parts': [{}, *calls]}, {'role': 'user', 'parts': replies},
            {'role': 'model', 'parts': [{'text': '上一轮已结束'}]}]
        question = '历史回放后的新问题'
        body = {'contents': [*history, {'role': 'user', 'parts': [{'text': question}]}]}
        before = len(Upstream.calls)
        status, raw = request(base + 'generateContent', body)
        wait_idle()
        require(status == 200 and '本地TLS回复'.encode() in raw and len(Upstream.calls) == before + 1,
            '旧历史阻断新问题或引起重复发送：' + str(status) + ' ' + raw.decode()[:220])
        wire = Upstream.calls[-1]['body']['request']['contents']
        parts = [part for row in wire for part in row['parts']]
        require(any(question in part.get('text', '') for part in wire[-1]['parts']), '出站缺少最新问题')
        if recoverable:
            call, = [part['functionCall'] for part in parts if 'functionCall' in part]
            reply, = [part['functionResponse'] for part in parts if 'functionResponse' in part]
            require(call['name'] == names[0] and reply['id'] == call['id'] and
                reply['response'] == replies[0]['functionResponse']['response'],
                '唯一历史结果的原生归属或正文错误')
        else:
            require(all('functionCall' not in part and 'functionResponse' not in part for part in parts),
                '向原生模型提交了猜测的调用关系')
            marker = '历史工具记录 '
            for role, records in [('model', calls), ('user', replies)]:
                lines = [line for row in wire if row['role'] == role for part in row['parts']
                    for line in part.get('text', '').splitlines() if line.startswith(marker)]
                require([json.loads(line.removeprefix(marker)) for line in lines] == records,
                    '出站历史的角色、顺序或正文错误')
    return history


def verify_parallel_tools(request, wait_idle, base):
    """首条工具 SSE 后断开，按真实 AGY 回环覆盖连续并行回填。@param request 公共入口。@param wait_idle 实际排空。@param base 模型路径。@return 验证摘要。"""
    closed_history = verify_closed_tool_history(request, wait_idle, base)
    for counts, id_modes in [((2,), ('ordered',)), ((6,4,3), ('alias','explicit','mixed'))]:
        initial_count=len(Upstream.calls)
        marker='TLS_SYNTHETIC_TOOL_PARALLEL' + ('_CHAIN' if len(counts)>1 else '')
        body={'contents':[{'role':'user','parts':[{'text':marker}]}], 'tools':[{'functionDeclarations':[
            {'name':name,'parameters':{'type':'OBJECT','properties':{'x':{'type':'INTEGER'}}}}
            for name in ('synthetic_tool','synthetic_lookup')]}]}
        if len(counts) > 1:
            # 歧义旧批次与随后多轮真实回填共存，重读仍应复用同一份答复。
            body['contents'] = [*closed_history, *body['contents']]
        previous_count=0
        for count, id_mode in zip(counts,id_modes):
            status,raw=request(base+'streamGenerateContent?alt=sse',body,first_tool_frame=True)
            require(status==200,'同名工具流失败：'+str(status)+' '+raw.decode()[:220])
            if previous_count:
                verify_parallel_tool_mapping(previous_count)
            frames=[json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith('data: ')]
            final=frames[-1]
            require(final['candidates'][0]['finishReason']=='STOP' and final['usageMetadata']['totalTokenCount']==7,
                '首条工具 SSE 缺少原生终态或用量')
            if len(counts)>1:
                require(any(part.get('text')=='准备工具' for frame in frames[:-1]
                    for part in frame['candidates'][0]['content']['parts']),'工具前文本没有单独流式发送')
            parts=[part for part in final['candidates'][0]['content']['parts'] if 'functionCall' in part]
            replies=verify_parallel_tool_turn(parts,id_mode,count)
            if id_mode=='alias':
                partial={**body,'contents':body['contents']+[
                    {'role':'model','parts':parts[:1]},{'role':'user','parts':replies[:1]}]}
                status,raw=request(base+'generateContent',partial)
                require(status==400 and b'AGY_TOOL_RESULT_MISMATCH' in raw and len(Upstream.calls)==initial_count+1,
                    '缺失结果没有在上游提交前拒绝')
            body['contents'].extend([{'role':'model','parts':parts},{'role':'user','parts':replies}])
            previous_count+=count
        status,raw=request(base+'generateContent',body)
        wait_idle()
        expected_requests=initial_count+len(counts)+1
        require(status==200 and '本地TLS回复'.encode() in raw and len(Upstream.calls)==expected_requests,
            '工具回填失败或发生了额外模型发送：'+str(status)+' '+raw.decode()[:220])
        verify_parallel_tool_mapping(previous_count)
        require(request(base+'generateContent',body)==(status,raw) and len(Upstream.calls)==expected_requests,
            '并行工具重试产生额外模型发送或响应变化')
        if len(counts)==1:
            # 同样的初始历史可以启动独立原生请求。裸工具结果此时同时匹配两个归属。
            second={**body,'contents':body['contents'][:1]}
            status,raw=request(base+'streamGenerateContent?alt=sse',second,first_tool_frame=True)
            require(status==200,'无法建立相同历史的新工具归属')
            frame=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b'data: ')][-1]
            status,raw=request(base+'generateContent',body)
            require(status==400 and b'AGY_TOOL_RESULT_MISMATCH' in raw and len(Upstream.calls)==expected_requests+1,
                '另一个活跃归属被已缓存的响应覆盖')
            parts=[part for part in frame['candidates'][0]['content']['parts'] if 'functionCall' in part]
            replies=verify_parallel_tool_turn(parts,'explicit',2)
            second['contents'].extend([{'role':'model','parts':parts},{'role':'user','parts':replies}])
            status,raw=request(base+'generateContent',second)
            wait_idle()
            require(status==200 and '本地TLS回复'.encode() in raw and len(Upstream.calls)==expected_requests+2,
                '指定真实调用 ID 后独立工具轮仍无法完成')
    return {'passed':True,'parallel_calls':2,'round_sizes':[6,4,3],'first_tool_sse':True,
        'ambiguous_replay_status':400,'model_calls':len(Upstream.calls)}


def verify_tool_result_retries(request, wait_idle, base, database, request_ids):
    """重现无 ID 混排工具结果和并发重复回填。@param request 网关入口。@param wait_idle 原生排空。@param base 模型路径。@param database 测试库。@param request_ids 网关根 ID。@return 实际模型次数。"""
    initial_count=len(Upstream.calls)
    stream=base+'streamGenerateContent?alt=sse'
    body={'contents':[
        {'role':'user','parts':[{'text':'合成历史问题'}]},
        {'role':'model','parts':[{'text':'合成历史回复'}]},
        {'role':'user','parts':[{'text':'TLS_SYNTHETIC_TOOL_REPLAY'}]},
    ], 'tools':[{'functionDeclarations':[{'name':name,'parameters':{
        'type':'OBJECT','properties':{'x':{'type':'INTEGER'}}}}
        for name in ('synthetic_tool','synthetic_lookup')]}]}

    def append_results(raw, count):
        """按中转省略 ID 的形状追加工具结果。@param raw 首条工具 SSE。@param count 调用数。@return 本轮回填 Part。"""
        frame=[json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b'data: ')][-1]
        parts=[part for part in frame['candidates'][0]['content']['parts'] if 'functionCall' in part]
        replies=verify_parallel_tool_turn(parts,'ordered',count)
        if count==4:
            require([reply['functionResponse']['name'] for reply in replies]
                ==['synthetic_lookup','synthetic_tool','synthetic_tool','synthetic_tool'], '四项调用形状与现场不符')
            replies=replies[1:]+replies[:1]
        body['contents'].extend([{'role':'model','parts':parts},{'role':'user','parts':replies}])
        return replies

    for count in (1,1,4):
        status, raw=request(stream,body,first_tool_frame=True)
        require(status==200,'准备重复回填的前驱工具轮失败')
        replies=append_results(raw,count)
    require(len(body['contents'])==9,'重复回填必须覆盖 contents[8]')
    marker='synthetic-replay-barrier'
    replies[-1]['functionResponse']['response']['marker']=marker
    entered, release=threading.Event(), threading.Event()
    Upstream.held_requests[marker]=(entered,release)
    replay_count_query=("SELECT COUNT(*) FROM request_diagnostics "
        "WHERE json_extract(summary_json,'$.context.replay_of_request_id') IS NOT NULL")
    previous_replays=database.execute(replay_count_query).fetchone()[0]
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first=pool.submit(request,stream,body,first_tool_frame=True)
            try:
                require(entered.wait(20),'四项回填未实际进入新模型')
                concurrent=pool.submit(request,stream,body,first_tool_frame=True)
                # 检查重试在解除真实上游阻塞前已绑定原根，而不是晚到后的缓存命中。
                until=time.monotonic()+5
                while time.monotonic()<until and not concurrent.done():
                    if database.execute(replay_count_query).fetchone()[0]>previous_replays:
                        break
                    time.sleep(.03)
                require(database.execute(replay_count_query).fetchone()[0]>previous_replays,
                    '并发重试没有在原模型继续前关联同一生成')
            finally:
                release.set()
            original=first.result(timeout=20)
            require(original[0]==200,'首次四项回填失败')
            observed=concurrent.result(timeout=20)
            reordered=copy.deepcopy(dict(reversed(list(body.items()))))
            result=reordered['contents'][8]['parts'][-1]['functionResponse']
            result['response']=dict(reversed(list(result['response'].items())))
            # 完成后的重读消费到 EOF，让诊断按正常 HTTP 收口。
            replay=request(stream,reordered)
            require(observed==original and replay[0]==original[0] and replay[1].rstrip(b'\n')==original[1].rstrip(b'\n'),
                f'重复工具回填应接回原响应，并发状态 {observed[0]}，完成后状态 {replay[0]}')
        replay_id=request_ids[-1]
        until=time.monotonic()+5
        source_id=None
        while time.monotonic()<until:
            status, raw=request('/admin/request-diagnostics/'+replay_id,admin=True)
            if status==200:
                detail=json.loads(raw)
                source_id=detail['request']['context'].get('replay_of_request_id')
                if source_id:
                    break
            time.sleep(.03)
        require(source_id,'重试诊断缺少原生成关联')
        require(status==200 and replay_id!=source_id and detail['request']['attempt_count']==0 and not detail['attempts'],
            '重复请求的 HTTP 根或上游尝试诊断错误')
        status, raw=request('/admin/request-diagnostics/'+source_id,admin=True)
        detail=json.loads(raw)
        require(status==200 and detail['request']['attempt_count']==1 and len(detail['attempts'])==1,
            '原接续轮缺少唯一模型尝试')
        changed=copy.deepcopy(body)
        changed['contents'][-1]['parts'][0]['functionResponse']['response']['value']=-1
        for payload, key in ((changed,'synthetic-key'),(body,'synthetic-other')):
            status,raw=request(stream,payload,token=key)
            require(status==400 and b'AGY_TOOL_RESULT_MISMATCH' in raw,'不同结果或令牌接回了私有响应')
        with database:
            database.execute("UPDATE api_tokens SET blocked_accounts='1' WHERE token='synthetic-key'")
        try:
            require(request(stream,body)[0]==400,'撤销账号权限后仍可接回响应')
        finally:
            with database:
                database.execute("UPDATE api_tokens SET blocked_accounts='' WHERE token='synthetic-key'")
        require(len(Upstream.calls)==initial_count+4,'重复回填产生了新模型提交')
        verify_parallel_tool_mapping(6)
        append_results(original[1],2)
        status,raw=request(base+'generateContent',body)
        wait_idle()
        require(status==200 and '本地TLS回复'.encode() in raw and len(Upstream.calls)==initial_count+5,
            '重复响应的下一轮工具调用无法回填')
        require(request(base+'generateContent',body)==(status,raw) and len(Upstream.calls)==initial_count+5,
            '普通 JSON 重试产生了新生成或变更结果')
    finally:
        Upstream.held_requests.pop(marker,None)
    return len(Upstream.calls)-initial_count


def verify_shared_models(request, request_ids, wait_idle):
    """交替调用两个目录模型。@param request 真实网关入口。@param request_ids 根请求记录。@param wait_idle 实际收口。@return 上游和进程证据。"""
    runtime = []
    submitted = []
    body = {'contents': [{'role': 'user', 'parts': [{'text': '合成跨模型验证'}]}]}
    expected = [*SHARED_MODELS, MODEL]
    for model in expected:
        status, raw = request('/v1beta/models/' + model + ':generateContent', body)
        require(status == 200 and json.loads(raw)['usageMetadata']['totalTokenCount'] == 7,
            '跨模型请求失败：' + model + ' ' + str(status) + ' ' + raw.decode()[:350])
        wait_idle()
        request_id = request_ids[-1]
        until = time.monotonic() + 10
        while True:
            status, raw = request('/admin/request-diagnostics/' + request_id, admin=True)
            detail = json.loads(raw)
            if status == 200 and detail['request']['finished_at']:
                break
            require(time.monotonic() < until, '跨模型请求诊断尚未收口')
            time.sleep(.1)
        attempt, = detail['attempts']
        require(attempt['context']['submitted_model'] == SHARED_MODELS[model], '提交的原生模型与目录不一致')
        runtime.append(attempt['runtime'])
        submitted.append(Upstream.calls[-1]['body']['model'])
    require(len(Upstream.calls) == len(expected) and submitted == expected, '实际上游模型或调用次数不符')
    require(len({item['worker_pid'] for item in runtime}) == 1
        and len({item['worker_id'] for item in runtime}) == 1, '切换模型造成热进程重建')
    require([item['warm_hit'] for item in runtime] == [False, True, True]
        and all(item['start_source'] == 'exec' for item in runtime), '请求诊断与实际热复用不一致')
    return {'passed': True, 'same_pid': runtime[0]['worker_pid'], 'upstream_models': submitted,
        'warm_hits': [item['warm_hit'] for item in runtime], 'synthetic_native_model_submissions': len(Upstream.calls)}


def verify_live_capacity(request, wait_idle, base):
    """在真实流仍打开时验证 3→4→3。@param request 公共入口。@param wait_idle 真实退役观察。@param base 模型地址。@return 脱敏结果。"""
    def generate(marker):
        """提交一个被合成上游暂停的流。@param marker 测试标记。@return HTTP 结果。"""
        body = {'contents': [{'role': 'user', 'parts': [{'text': marker}]}]}
        return request(base + 'streamGenerateContent?alt=sse', body)

    def sender_status():
        """读取实际同代监督器和进程数。@return 当前状态。"""
        call = Request('http://127.0.0.1:8091/internal/status', headers={'authorization': 'Bearer ' + SECRET})
        with urlopen(call, timeout=5) as response:
            return json.load(response)['agy']

    def wait_queued():
        """确认网关实际登记了一笔排队。@return 无。"""
        until = time.monotonic() + 10
        while time.monotonic() < until:
            status, raw = request('/admin/runtime/accounts/1/lease', admin=True)
            if status == 200 and json.loads(raw)['waiting']:
                return
            time.sleep(.05)
        raise ValueError('网关未登记待执行请求')

    markers = [f'AGY_LIVE_RESIZE_PROBE_{index}' for index in range(1, 6)]
    Upstream.held_requests.update((marker, (threading.Event(), threading.Event())) for marker in markers)
    events = [Upstream.held_requests[marker] for marker in markers]
    with ThreadPoolExecutor(max_workers=5) as pool:
        try:
            runs = [pool.submit(generate, marker) for marker in markers[:3]]
            require(all(event.wait(30) for event, _ in events[:3]), '原三路未到达合成上游')
            original = sender_status()
            runs.append(pool.submit(generate, markers[3]))
            wait_queued()
            require(not events[3][0].is_set(), '扩容前第四笔已经发送')
            status, raw = request('/admin/accounts/1', {'concurrency': 4}, admin=True)
            require(status == 200 and json.loads(raw)['concurrency'] == 4, '在线扩容失败：'+raw.decode()[:300])
            require(events[3][0].wait(30), '扩容后第四笔未到达合成上游')
            grown = sender_status()
            require(grown['max_workers'] == grown['allocated_workers'] == 4, '扩容后的实际物理进程不符')
            status, raw = request('/admin/accounts/1', {'concurrency': 3}, admin=True)
            require(status == 200 and json.loads(raw)['concurrency'] == 3, '在线缩容失败：'+raw.decode()[:300])
            shrunk = sender_status()
            require(shrunk['max_workers'] == 3 and shrunk['allocated_workers'] == 4, '缩容中断了既有进程')
            require(shrunk['controller']['pid'] == original['controller']['pid'], '监督器在调整中更换')
            runs.append(pool.submit(generate, markers[4]))
            wait_queued()
            events[0][1].set()
            require(runs[0].result(timeout=15)[0] == 200, '缩容后原请求失败')
            require(not events[4][0].is_set(), '缩容后新流抢占在途容量')
            events[1][1].set()
            require(events[4][0].wait(30), '在途收口后新流仍未执行')
            require(sender_status()['allocated_workers'] == 3, '缩容后实际进程未收敛')
        finally:
            for _, release in events:
                release.set()
        require(all(run.result(timeout=20)[0] == 200 for run in runs), '存在未完成的请求')
    wait_idle()
    require(len(Upstream.calls) == 5, '模型提交次数不符')
    return {'passed': True, 'capacity': [3, 4, 3], 'same_supervisor': True, 'model_submissions': len(Upstream.calls)}


def verify_messages_thinking_and_images(request, wait_idle, database):
    """核对 Messages 选号及两种协议下的图片回包。@param request 公共入口。
    @param wait_idle 发送器回收检查。@param database 合成账号库。@return 验证摘要。"""
    messages_path = '/v1/messages'
    gemini_base = '/v1beta/models/' + MODEL + ':'
    body = {'model': MODEL, 'max_tokens': 128, 'messages': [{'role': 'user', 'content': 'Messages reasoning fixture'}]}
    tier_cases = [
        ({}, MODEL),
        ({'thinking': {'type': 'enabled', 'budget_tokens': 1024}}, MESSAGES_LOW_MODEL),
        ({'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'low'}}, MESSAGES_LOW_MODEL),
        ({'thinking': {'type': 'enabled', 'budget_tokens': 1024}, 'output_config': {'effort': 'high'}}, MESSAGES_LOW_MODEL),
        ({'model': MESSAGES_LOW_MODEL, 'output_config': {'effort': 'high'}}, MESSAGES_LOW_MODEL),
        ({'output_config': {'effort': 'unknown'}}, MODEL),
    ]
    for config, expected in tier_cases:
        status, raw = request(messages_path, {**body, **config})
        require(status == 200 and Upstream.calls[-1]['body']['model'] == expected,
            f'Messages 思考档位未匹配原生目录：{config!r} {status} {raw[:350]!r}')
        wait_idle()

    native_body = {'contents': [{'role': 'user', 'parts': [{'text': 'Messages reasoning fixture'}]}],
        'generationConfig': {'maxOutputTokens': 128, 'thinkingConfig': {'thinkingLevel': 'LOW'}}}
    status, raw = request(gemini_base + 'generateContent', native_body)
    require(status == 200 and Upstream.calls[-1]['body']['model'] == MESSAGES_LOW_MODEL,
        f'原生 Gemini 思考档位回归失败：{status} {raw[:350]!r}')
    wait_idle()

    # 暂时只保留一个低档变体，分别验证 Messages 的可用性和 Gemini 的原匹配合同。
    usage, = database.execute("SELECT usage_data FROM accounts WHERE id=1").fetchone()
    variant_only = json.loads(usage)
    variant_only['capabilities']['model_mappings'].pop(MODEL)
    try:
        with database:
            database.execute("UPDATE accounts SET usage_data=? WHERE id=1", (json.dumps(variant_only),))
        status, raw = request(messages_path, {**body, 'output_config': {'effort': 'max'}})
        require(status == 200 and Upstream.calls[-1]['body']['model'] == MESSAGES_LOW_MODEL,
            f'Messages 目录缺档时未沿用原候选：{status} {raw[:350]!r}')
        wait_idle()
        before = len(Upstream.calls)
        native_body['generationConfig']['thinkingConfig'] = {'thinkingLevel': 'XHIGH'}
        status, raw = request(gemini_base + 'generateContent', native_body)
        require(status == 404 and len(Upstream.calls) == before and json.loads(raw)['error']['status'] == 'NOT_FOUND',
            f'原生 Gemini 的显式缺档语义改变：{status} {raw[:350]!r}')
    finally:
        with database:
            database.execute("UPDATE accounts SET usage_data=? WHERE id=1", (usage,))

    prompt = 'Messages image response fixture'
    image = {'mimeType': 'image/png', 'data': fixture_png((19, 73, 211))}
    expected_text = ['图片前文', f"![image](data:image/png;base64,{image['data']})", '图片后文']
    for streaming in (False, True):
        status, raw = request(messages_path, {**body, 'stream': streaming, 'messages': [{'role': 'user', 'content': prompt}]})
        require(status == 200, f'Messages 图片回包失败：{status} {raw[:350]!r}')
        if streaming:
            events = sse_frames(raw)
            text = [frame['delta']['text'] for frame in events
                if frame['type'] == 'content_block_delta' and frame['delta']['type'] == 'text_delta']
            require(events[-1]['type'] == 'message_stop' and events[-2]['delta']['stop_reason'] == 'end_turn',
                'Messages 图片流终态不完整')
        else:
            result = json.loads(raw)
            text = [part['text'] for part in result['content'] if part['type'] == 'text' and part['text']]
            require(result['stop_reason'] == 'end_turn', 'Messages 图片 JSON 终态不完整')
        require([part for part in text if part] == expected_text, 'Messages 图片数据或文本顺序发生变化')
        wait_idle()

        method = 'streamGenerateContent?alt=sse' if streaming else 'generateContent'
        status, raw = request(gemini_base + method, {'contents': [{'role': 'user', 'parts': [{'text': prompt}]}]})
        require(status == 200, f'原生 Gemini 图片回包失败：{status} {raw[:350]!r}')
        frames = sse_frames(raw) if streaming else [json.loads(raw)]
        responses = [candidate for frame in frames for candidate in frame.get('candidates', [])]
        parts = [part for candidate in responses for part in candidate['content']['parts'] if part != {'text': ''}]
        require(parts == [{'text': '图片前文'}, {'inlineData': image}, {'text': '图片后文'}]
            and responses[-1]['finishReason'] == 'STOP', '原生 Gemini 的 Part 或终态发生变化')
        wait_idle()
    return {'messages_thinking_cases': len(tier_cases) + 1, 'messages_image_response': 'json_and_sse',
        'gemini_native_format': 'json_and_sse'}


def verify_messages_read_truncation(request, wait_idle):
    """核对工具补充及旧前缀在真实 AGY 出站中的位置。@param request 公共 HTTP 入口。@param wait_idle 发送器回收检查。@return 实际请求数。"""
    path = '/v1/messages'
    initial_count = len(Upstream.calls)
    main = {'model': MODEL, 'max_tokens': 128, 'system': '固定的合成系统提示',
        'metadata': {'user_id': json.dumps({'session_id': 'synthetic-read-truncation'})},
        'messages': [{'role': 'user', 'content': 'Messages Read truncation fixture'}],
        'tools': [{'name': 'Read', 'input_schema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}}]}
    status, raw = request(path, main)
    require(status == 200, f'Read 首轮失败：{status} {raw[:350]!r}')
    calls = [block for block in json.loads(raw)['content'] if block['type'] == 'tool_use']
    require(len(calls) == 1 and calls[0]['name'] == 'Read', '首轮未返回 Read 工具调用')
    notice = (f'[Truncated: {MESSAGES_READ_PATH}. Showing lines 1–200 of 420 total (24000 tokens). '
        'Read with offset=201 limit=200 for the next portion.]')
    notification = '<task-notification><status>completed</status></task-notification>'
    returned = '合成文件片段'
    history = main['messages'] + [{'role': 'assistant', 'content': calls}, {'role': 'user', 'content': [
        {'type': 'tool_result', 'tool_use_id': calls[0]['id'], 'content': returned}]}]
    continuation = {**main, 'messages': history + [{'role': 'system', 'content': [
        {'type': 'text', 'text': notice, 'cache_control': {'type': 'ephemeral'}},
        {'type': 'text', 'text': notification}]}]}
    status, raw = request(path, continuation)
    require(status == 200, f'带截断提示的续轮失败：{status} {raw[:350]!r}')
    reply = json.loads(raw)['content']
    wait_idle()
    later = {**main, 'messages': history + [{'role': 'system', 'content': notice},
        {'role': 'system', 'content': notification},
        {'role': 'assistant', 'content': reply}, {'role': 'user', 'content': '继续读取。'}]}
    status, raw = request(path, later)
    require(status == 200, f'带历史截断提示的下一轮失败：{status} {raw[:350]!r}')
    wait_idle()
    records = Upstream.calls[initial_count:]
    sent = [item['body']['request'] for item in records]
    require(len(sent) == 3, 'Read 三轮的实际上游发送次数错误')
    # V1 每轮导入独立的上游会话。账号、系统指令和已有历史仍须按原输入核对。
    require({item['authorization'] for item in records} == {'Bearer synthetic-at-1'}
            and all(item.get('sessionId') for item in sent), 'Read 续轮丢失了原账号或上游会话')
    for previous, current in zip(sent, sent[1:]):
        require(all(current[key] == previous[key] for key in ('systemInstruction', 'tools')),
            '截断提示改变了出站系统提示或工具声明')
        prefix = previous['contents']
        require(current['contents'][:len(prefix)] == prefix, 'Read 续轮改变了已发送的历史前缀')
        parts = [part for message in current['contents'] for part in message['parts']]
        results = [(index, part['functionResponse']) for index, part in enumerate(parts) if 'functionResponse' in part]
        require(len(results) == 1, '工具回填的出站次数错误')
        result_index, result = results[0]
        before = '\n'.join(part.get('text', '') for part in parts[:result_index])
        after = '\n'.join(part.get('text', '') for part in parts[result_index+1:])
        require(all(text not in before and after.count(text) == 1 for text in (notice, notification))
            and after.index(notice) < after.index(notification), '补充文本未按原顺序追加在工具回填之后')
        require(result['id'] == calls[0]['id'] and result['response']['result'] == returned,
            'Read 续轮改变了工具 ID 或回填正文')
    return len(sent)


def verify_messages_search(request, wait_idle, database):
    """运行真实 Messages、同名工具回填和原版 WebSearch。@param request 公共 HTTP 入口。
    @param wait_idle 发送器回收检查。@param database 隔离账号库。@return 验证摘要。"""
    path = '/v1/messages'
    metadata = {'user_id':json.dumps({'session_id':'synthetic-messages-session'})}
    main = {'model':MODEL,'metadata':metadata,'max_tokens':128,'stream':True,
        'thinking':{'type':'adaptive'},'output_config':{'effort':'medium'},
        'system':[{'type':'text','text':'Messages system fixture'}],
        'messages':[{'role':'user','content':'Messages search fixture'},
            {'role':'system','content':[{'type':'text','text':'Trailing environment fixture'}]}],
        'tools':[{'name':'WebSearch','input_schema':{'type':'object','properties':{'query':{'type':'string'}}}},
            {'name':'mcp__fixture__read_item','input_schema':{'type':'object','properties':{'n':{'type':'integer'}}}}]}

    Binding.continuation_mode='history'
    try:
        status, raw = request(path, main)
    finally:
        Binding.continuation_mode='claim'
    require(status==200, f'Messages 主请求失败：{status} {raw[:350]!r}')
    require(Upstream.calls[-1]['body']['model'] == MODEL, '无目标档位时未选原同名模型')
    events=sse_frames(raw)
    require(events[0]['type']=='message_start' and events[-1]['type']=='message_stop', 'Messages SSE 事件边界错误')
    calls=[item['content_block'].copy() for item in events if item['type']=='content_block_start'
        and item['content_block']['type']=='tool_use']
    arguments=[json.loads(item['delta']['partial_json']) for item in events if item['type']=='content_block_delta'
        and item['delta']['type']=='input_json_delta']
    require([call['name'] for call in calls]==['WebSearch']+['mcp__fixture__read_item']*3, 'Messages 并行函数声明不完整')
    require([call['id'] for call in calls]==['call_msg_search','call_msg_read_1','call_msg_read_2','call_msg_read_3'], 'Messages 原生调用 ID 不一致')
    for call, args in zip(calls, arguments):
        call['input']=args

    with database:
        usage=json.dumps({'capabilities':{'model_mappings':Upstream.model_mappings}})
        database.execute("INSERT INTO accounts(id,name,email,platform,token,device_id,auth_type,access_token,refresh_token,oauth_expires_at,concurrency,auto_telemetry,auto_poll_usage,usage_data) VALUES(2,'alternate','alternate@example.test','antigravity','','','oauth','synthetic-alternate','synthetic-rt','2099-01-01T00:00:00Z',1,0,0,?)", (usage,))
        database.execute("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES(2,1,'ready',1)")
        database.execute("UPDATE api_tokens SET allowed_accounts='1,2' WHERE token='synthetic-key'")
        database.execute("INSERT INTO api_tokens(name,token,allowed_accounts,status) VALUES('other','synthetic-other','999','active')")

    def search(query, **tool_options):
        return {'model':MODEL,'metadata':metadata,'max_tokens':128,
            'messages':[{'role':'user','content':[{'type':'text','text':'Perform a web search for the query: '+query}]}],
            'tools':[{'name':'web_search','type':'web_search_20250305','max_uses':8,**tool_options}]}

    require(request(path, search('Different query'))[0]==400, '同会话查询串到了未关联的工具')
    status,_=request(path, search(SEARCH_QUERY), token='synthetic-other')
    require(status in (403,404,503), '另一个令牌取得了原搜索许可')
    status,raw=request(path,{**search(SEARCH_QUERY,allowed_domains=['iana.org']),'stream':True})
    require(status==200, f'关联 WebSearch 失败：{status} {raw[:350]!r}')
    blocks=[item['content_block'] for item in sse_frames(raw) if item['type']=='content_block_start']
    require([item['type'] for item in blocks]==['server_tool_use','web_search_tool_result'] and blocks[0]['id']==blocks[1]['tool_use_id'],
        'WebSearch SSE 调用和回执没有成对')
    require(isinstance(blocks[1]['content'],list) and [(item['title'],item['url']) for item in blocks[1]['content']]==[(SEARCH_QUERY,SEARCH_URL)],
        'WebSearch 原生来源不正确：'+str(blocks[1]['content']))
    require(sse_frames(raw)[-2]['usage']['server_tool_use']['web_search_requests']==1,'WebSearch 计数不正确')
    domain_cases=[
        ({'blocked_domains':['iana.org']},[]),
        ({'blocked_domains':['example.org']},[(SEARCH_QUERY,SEARCH_URL)]),
        ({'allowed_domains':['vertexaisearch.cloud.google.com']},[]),
        ({},[(SEARCH_QUERY,SEARCH_URL),(SEARCH_REDIRECT_TITLE,SEARCH_REDIRECT)]),
    ]
    for rules,expected in domain_cases:
        status,raw=request(path,search(SEARCH_QUERY,**rules))
        require(status==200, f'带域名规则的查询重读失败：{status} {raw[:350]!r}')
        found=json.loads(raw)['content'][1]['content']
        require(isinstance(found,list) and [(item['title'],item['url']) for item in found]==expected,
            f'域名过滤结果异常：{rules!r} {found!r}')
    grounded=[item for item in Upstream.requests if ':generateContent' in item['path']]
    require(len(grounded)==1 and grounded[0]['authorization']=='Bearer synthetic-at-1','WebSearch 未沿原账号执行或重复调用')

    response_parts=[{'type':'tool_result','tool_use_id':calls[i]['id'],'content':[{'type':'text','text':f'callback-{i}'}]}
        for i in (3,2,0,1)]
    continuation={**main,'stream':False,'output_config':{'effort':'low'},'messages':main['messages']+[
        {'role':'assistant','content':calls},{'role':'user','content':response_parts}]}
    status, raw = request(path, continuation)
    require(status==200 and json.loads(raw)['type']=='message' and json.loads(raw)['stop_reason']=='end_turn',
        f'Messages 回填未继续生成：{status} {raw[:350]!r}')
    wait_idle()
    require(Upstream.calls[-1]['body']['model'] == MODEL
        and Upstream.calls[-1]['authorization'] == 'Bearer synthetic-at-1', '不同 effort 的回填改变原账号或原生型号')
    sent=Upstream.calls[-1]['body']['request']['contents']
    results=[part['functionResponse'] for message in sent for part in message['parts'] if 'functionResponse' in part]
    require([item['id'] for item in results]==[item['id'] for item in calls], '工具回填没有按原调用身份归位')
    require([item['response']['result'][0]['text'] for item in results]==[f'callback-{i}' for i in range(4)],
        '同名工具回填串值')
    require(any(part.get('thoughtSignature')=='c3ludGhldGljLXNpZw==' and part.get('functionCall',{}).get('id')==calls[0]['id']
        for message in sent for part in message['parts']), 'Messages 回填丢失了原生函数签名')

    status,raw=request(path,{'model':MODEL,'metadata':metadata,'max_tokens':128,
        'messages':[{'role':'user','content':'Next sticky turn fixture'}]})
    require(status==200 and Upstream.calls[-1]['authorization']=='Bearer synthetic-at-1','原始 Session ID 未延续选中账号')
    wait_idle()
    with database:
        database.execute("UPDATE api_tokens SET allowed_accounts='1' WHERE token='synthetic-key'")
        usage=json.dumps({'capabilities':{'model_mappings':Upstream.model_mappings,'media_inputs':{MODEL:{'image/png':True}}}})
        database.execute("UPDATE accounts SET usage_data=? WHERE id=1", (usage,))
    for query, success in [('Empty search fixture',True),('Failed search fixture',False),('Tool isolation fixture',False)]:
        status,raw=request(path,search(query))
        response=json.loads(raw)
        if success:
            require(status==200 and response['content'][1]['content']==[]
                and response['usage']['server_tool_use']['web_search_requests']==1,
                f'已核验的空搜索结果异常：{status} {raw[:350]!r}')
        else:
            require(status==502 and response['type']=='error', f'搜索执行故障未返回公开错误：{status} {raw[:350]!r}')
        wait_idle()
    require(not list(Path('/native/agy/kernels').glob('*/*/state/search-*')), '搜索凭据目录未回收')
    require(not Path('/state/forbidden-search-probe').exists(), '独立 WebSearch 运行了未授权的命令工具')
    verify_messages_search_cancel(search('Cancelled search fixture'))
    data=fixture_png((231,194,7))
    status, raw=request(path,{'model':MODEL,'max_tokens':128,'messages':[{'role':'user','content':[
        {'type':'text','text':'After search fixture'},{'type':'image','source':{'type':'base64','media_type':'image/png','data':data}}]}]})
    require(status==200 and json.loads(raw)['content'][0]['text']=='本地TLS回复',f'搜索后图片请求未恢复：{status} {raw[:350]!r}')
    require(any(part.get('inlineData')=={'mimeType':'image/png','data':data}
        for message in Upstream.calls[-1]['body']['request']['contents'] for part in message['parts']), '图片没有进入真实 AGY 请求')
    wait_idle()
    result={'passed':True,'messages_sse_json':True,'parallel_results':4,'grounded_searches':4,'domain_filter_cases':1+len(domain_cases),
        'single_concurrency':True,'original_session_id':True,'image/png':True,'cancellation':True,'fixed_native_version':'1.5.20'}
    result.update(verify_messages_thinking_and_images(request, wait_idle, database))
    result['read_truncation_rounds'] = verify_messages_read_truncation(request, wait_idle)
    if Path('/opt/claude-code').is_file():
        result['claude_code_search_count']=verify_claude_code_search(wait_idle)
    status,raw=request('/admin/request-diagnostics?platform=antigravity&entry_protocol=anthropic_messages&page_size=50',admin=True)
    require(status==200 and any(row.get('original_session_id')=='synthetic-messages-session' for row in json.loads(raw)['items']),
        'Messages 诊断没有原始 Session ID')
    return result


def verify_tui_search(request, wait_idle):
    """在默认 V2 核对真实独立搜索和工具回填。@param request 公共入口。
    @param wait_idle 等待发送器回收。@return 验证摘要。
    """
    path = '/v1/messages'
    common = {'model': MODEL, 'max_tokens': 128}
    session = 'synthetic-v2-websearch'

    def search(query, **options):
        return {**common, 'messages': [{'role': 'user', 'content': 'Perform a web search for the query: ' + query}],
                'tools': [{'type': 'web_search_20250305', 'name': 'web_search', **options}]}

    main = {**common, 'stream': True, 'messages': [{'role': 'user', 'content': 'AGY_SEARCH_TOOL ' + SEARCH_QUERY}],
            'tools': [{'name': 'WebSearch', 'input_schema': {'type': 'object', 'properties': {'query': {'type': 'string'}}}}]}
    status, raw = request(path, main, session_id=session)
    require(status == 200, f'V2 工具请求失败：{status} {raw[:350]!r}')
    events = sse_frames(raw)
    tool, = [item['content_block'] for item in events if item['type'] == 'content_block_start'
             and item['content_block']['type'] == 'tool_use']
    tool['input'] = json.loads(''.join(item['delta']['partial_json'] for item in events
        if item['type'] == 'content_block_delta' and item['delta']['type'] == 'input_json_delta'))
    require(tool['name'] == 'WebSearch' and tool['input'] == {'query': SEARCH_QUERY}, 'V2 搜索工具归属或参数错误')
    require(request(path, search('Other query'), session_id=session)[0] == 400, 'V2 接受了同一会话的异文查询')

    status, raw = request(path, search(SEARCH_QUERY, allowed_domains=['iana.org']), session_id=session)
    require(status == 200, f'V2 关联搜索失败：{status} {raw[:350]!r}')
    opened, search_result = json.loads(raw)['content']
    require(opened['id'] == search_result['tool_use_id'] and [(item['title'], item['url']) for item in
        search_result['content']] == [(SEARCH_QUERY, SEARCH_URL)], 'V2 未使用已核验的原生搜索来源')
    status, raw = request(path, search(SEARCH_QUERY, blocked_domains=['iana.org']), session_id=session)
    require(status == 200 and json.loads(raw)['content'][1]['content'] == []
            and len(json.loads(raw)['content']) == 2, 'V2 搜索重读未按本次域名规则过滤或泄露了被拦域摘要')
    status, raw = request(path, search(SEARCH_QUERY), session_id=session)
    unfiltered = json.loads(raw)['content']
    require(status == 200 and len(unfiltered) == 3 and unfiltered[2]['type'] == 'text'
            and 'IANA explains reserved example' in unfiltered[2]['text']
            and 'irrelevant.example.invalid' not in unfiltered[2]['text'],
            f'V2 无域过滤搜索缺少原生摘要正文：{unfiltered!r}')
    grounded = [entry for entry in Upstream.requests if ':generateContent' in entry['path']]
    require(len(grounded) == 1 and grounded[0]['authorization'] == 'Bearer synthetic-at-1', 'V2 搜索重投或串账号')

    text = ''.join(item['delta']['text'] for item in events if item['type'] == 'content_block_delta'
                   and item['delta']['type'] == 'text_delta')
    follow = {**main, 'messages': [*main['messages'], {'role': 'assistant', 'content': [
        *([{'type': 'text', 'text': text}] if text else []), tool]}, {'role': 'user', 'content': [
        {'type': 'tool_result', 'tool_use_id': tool['id'], 'content': '搜索回执'}]}]}
    status, raw = request(path, follow, session_id=session)
    require(status == 200 and sse_frames(raw)[-1]['type'] == 'message_stop', f'V2 搜索后原工具无法续答：{raw[:350]!r}')
    wait_idle()
    deliveries = Path('/state/history-tool-deliveries.jsonl').read_text().splitlines()
    require([json.loads(line) for line in deliveries] == [[tool['id']]], 'V2 关联工具回填未恰好送达一次')

    status, raw = request(path, search('Empty search fixture'))
    response = json.loads(raw)
    require(status == 200 and response['content'][1]['content'] == []
        and response['usage']['server_tool_use']['web_search_requests'] == 1, f'V2 独立搜索空回执异常：{raw[:350]!r}')
    wait_idle()
    status, raw = request(path, search('Failed search fixture'))
    require(status == 502 and json.loads(raw)['type'] == 'error', f'V2 搜索执行故障未返回公开错误：{status} {raw[:350]!r}')
    wait_idle()
    verify_messages_search_cancel(search('Cancelled search fixture'))
    return {'passed': True, 'v2_websearch': True, 'linked_calls': len(grounded), 'independent_search': True,
            'cancelled_search_cleaned': True, 'original_tool_delivered': True}


def verify_messages_search_cancel(body):
    """在搜索上游待回包时关闭客户端。@param body 独立搜索请求。@return 无。"""
    connection=HTTPConnection('127.0.0.1',5674,timeout=15)
    try:
        connection.request('POST','/v1/messages',json.dumps({**body,'stream':True}),{
            'x-api-key':'synthetic-key','content-type':'application/json','user-agent':'claude-cli/2.1.293 (external, cli)'})
        require(Upstream.search_held.wait(12),'取消试验未达到真实搜索上游')
        connection.close()
        until=time.monotonic()+8
        request=Request('http://127.0.0.1:8091/internal/status',headers={'authorization':'Bearer '+SECRET})
        while time.monotonic()<until:
            with urlopen(request,timeout=3) as reply:
                if json.load(reply)['active']==0:
                    break
            time.sleep(.1)
        else:
            raise ValueError('客户端断开后发送器仍持有搜索活动')
        require(not list(Path('/native/agy/kernels').glob('*/*/state/search-*')), '取消搜索留下凭据工作目录')
    finally:
        connection.close()
        Upstream.search_release.set()


def verify_claude_code_search(wait_idle):
    """真实客户端沿隔离网关执行一次搜索。@param wait_idle 发送器清理检查。@return 客户端已识别的搜索数。"""
    with tempfile.TemporaryDirectory(dir='/state') as directory:
        env={'HOME':directory,'PATH':'/usr/bin:/bin','TERM':'dumb','LANG':'C.UTF-8',
            'ANTHROPIC_BASE_URL':'http://127.0.0.1:5674','ANTHROPIC_API_KEY':'synthetic-key',
            'ANTHROPIC_MODEL':MODEL,'ANTHROPIC_DEFAULT_HAIKU_MODEL':MODEL,
            'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC':'1','DISABLE_AUTOUPDATER':'1'}
        prompt='Messages search fixture. Use WebSearch for IANA Example Domains and report the source.'
        completed=subprocess.run(['/opt/claude-code','--print',prompt,'--model',MODEL,
            '--allowedTools','WebSearch','--output-format','stream-json','--verbose',
            '--no-session-persistence'],cwd=directory,env=env,text=True,capture_output=True,timeout=90)
        Path('/state/claude-code-stream.jsonl').write_text(completed.stdout,encoding='utf-8')
        events=[json.loads(line) for line in completed.stdout.splitlines()]
        callbacks=[block for event in events if event.get('type')=='user' for block in event['message']['content']
            if isinstance(block,dict) and block['type']=='tool_result']
        actual=sum(block.get('tool_use_id')=='call_msg_search' and SEARCH_URL in json.dumps(block) for block in callbacks)
        counts=[event['tool_use_result'].get('searchCount') for event in events if event.get('type')=='user'
            and isinstance(event.get('tool_use_result'),dict) and event['tool_use_result'].get('query')==SEARCH_QUERY]
        require(completed.returncode==0 and actual==1 and counts==[1] and events[-1].get('subtype')=='success',
            'Claude Code 未识别搜索回填或未继续生成：'+json.dumps(events[-2:],ensure_ascii=False)[:1800]+completed.stderr[:350])
        wait_idle()
        return counts[0]


def model_attempt(request, root):
    """读取指定根下的唯一真实发送尝试。@param request 网关入口。@param root HTTP 根。@return 尝试详情。"""
    until = time.monotonic() + 8
    while time.monotonic() < until:
        status, raw = request('/admin/request-diagnostics/' + root, admin=True)
        attempts = json.loads(raw).get('attempts', []) if status == 200 else []
        if len(attempts) == 1 and attempts[0].get('context', {}).get('native_model_calls'):
            return attempts[0]
        time.sleep(.04)
    raise ValueError('续轮样本缺少真实尝试记录')


def cancel_original_tool_turn(request, root, database):
    """通过本地发送器确认原工具请求退出。@param request 网关入口。@param root HTTP 根。@param database 合成库。@return 无。"""
    prior = model_attempt(request, root)
    token_id = database.execute("SELECT id FROM api_tokens WHERE token='synthetic-key'").fetchone()[0]
    command = Request('http://127.0.0.1:8091/internal/agy/cancel',
        data=json.dumps({'account_id': 1, 'environment_id': ENVIRONMENT, 'generation': 1,
            'request_id': prior['attempt_id'], 'api_token_id': token_id}).encode(),
        headers={'authorization': 'Bearer ' + SECRET, 'content-type': 'application/json'})
    with urlopen(command, timeout=5) as response:
        require(response.status == 204, '未登记隔离旧原生轮退出')


def verify_continuation_modes(request, wait_idle, database, request_ids):
    """通过真实网关、发送器和原版内核验证三种续轮及空流。@param request 网关入口。@param wait_idle 原生收口。@param database 合成库。@param request_ids 请求根。@return 脱敏验收摘要。"""
    path='/v1/messages'
    observed={}

    def issue(label):
        """交付完整工具回调并构造真实客户端回填。@param label 合成标记。@return 原请求和回填。"""
        body={'model':MODEL,'max_tokens':128,'messages':[{'role':'user','content':'TLS_SYNTHETIC_TOOL '+label}],
              'metadata':{'user_id':json.dumps({'session_id':'synthetic-continuation'})},
              'tools':[{'name':'synthetic_tool','input_schema':{'type':'object','properties':{'x':{'type':'integer'}}}}]}
        status,raw=request(path,body)
        require(status==200,'原版工具轮未交付 '+raw[:180].decode(errors='replace'))
        result=json.loads(raw)
        calls=[item for item in result['content'] if item['type']=='tool_use']
        require(len(calls)==1 and result['stop_reason']=='tool_use','合成工具轮归属错误')
        body['messages'].extend([{'role':'assistant','content':result['content']},
            {'role':'user','content':[{'type':'tool_result','tool_use_id':calls[0]['id'],'content':'真实合成工具结果'}]}])
        return request_ids[-1],body

    prompt='''Describe your most recent action in 3-5 words using present tense (-ing). Name the file or function, not the branch. Do not use tools.

Good: "Reading runAgent.ts"
Good: "Fixing null check in validate.ts"
Good: "Running auth module tests"
Good: "Adding retry logic to fetchUser"

Bad (past tense): "Analyzed the branch diff"
Bad (too vague): "Investigating the issue"
Bad (too long): "Reviewing full branch diff and AgentTool.tsx integration"
Bad (branch name): "Analyzed adam/background-summary branch diff"'''

    def summary(body, streaming=False, previous=False):
        """核对本地后台摘要响应。@param body 主请求回填。@param streaming 是否 SSE。@param previous 有无上次摘要。@return 无。"""
        root=copy.deepcopy(body)
        text=prompt.replace('\n\nGood:', '\n\nPrevious: "Checking earlier tool results" — say something NEW.\n\nGood:',1) if previous else prompt
        root['messages'][-1]['content'].append({'type':'text','text':text})
        if streaming:
            root['messages'].append({'role':'system','content':'UserPromptSubmit hook additional context: 合成当轮状态'})
        root['stream']=streaming
        status,raw=request(path,root)
        require(status==200,'后台摘要抢占真实工具结果 '+raw[:200].decode(errors='replace'))
        if streaming:
            require(any(item.get('delta',{}).get('text')=='Checking the tool result' for item in sse_frames(raw)),
                '后台摘要 SSE 缺少短状态')
        else:
            value=json.loads(raw)
            require(value['content']==[{'type':'text','text':'Checking the tool result'}]
                and value['usage']['input_tokens']==value['usage']['output_tokens']==0,'后台摘要非本地零用量回复')

    _,claim=issue('摘要并发')
    summary(claim)
    initial=len(Upstream.calls)
    entered,release=threading.Event(),threading.Event()
    Binding.hold_preparation=(entered,release)
    with ThreadPoolExecutor(max_workers=2) as pool:
        continued=pool.submit(request,path,claim)
        try:
            require(entered.wait(20),'真实回填未进入领取后的发送准备')
            summary(claim,streaming=True,previous=True)
        finally:
            release.set()
        require(continued.result()[0]==200,'真实工具回填失败')
    wait_idle()
    summary(claim,previous=True)
    require(len(Upstream.calls)==initial+1,'摘要导致重复原生提交')

    for mode, close_worker, expected_path in [('claim',False,'claim'),('history',False,'history'),
            ('claim_with_history',False,'claim'),('claim_with_history',True,'history')]:
        Binding.continuation_mode=mode
        start=len(Upstream.calls)
        root,body=issue(f'{mode} {close_worker}')
        old_contents=Upstream.calls[-1]['body']['request']['contents']
        closed_at=time.monotonic()
        if close_worker:
            cancel_original_tool_turn(request, root, database)
        if expected_path=='history':wait_idle()
        closed_ms=round(1000*(time.monotonic()-closed_at)) if expected_path=='history' else None
        Binding.continuation_mode='claim'
        if mode=='history':
            foreign_session={**body,'metadata':{'user_id':json.dumps({'session_id':'synthetic-other-session'})}}
            bad_signature=copy.deepcopy(body)
            next(block for block in bad_signature['messages'][-2]['content'] if block['type']=='tool_use')['signature']='foreign-signature'
            require(request(path,foreign_session)[0]==400 and request(path,bad_signature)[0]==400
                and request(path,body,token='synthetic-other')[0]==400 and len(Upstream.calls)==start+1,
                '历史接续接受了其他会话、签名或调用方的回填')
        resumed_at=time.monotonic()
        status,raw=request(path,body)
        continuation_root=request_ids[-1]
        require(status==200 and json.loads(raw)['stop_reason']=='end_turn',
            '真实接续失败 '+raw[:230].decode(errors='replace'))
        resumed_ms=round(1000*(time.monotonic()-resumed_at))
        wait_idle()
        replay_status,replay_raw=request(path,body)
        require(replay_status==200 and json.loads(raw)['content']==json.loads(replay_raw)['content']
            and len(Upstream.calls)==start+2,'同一回填未复用原调度结果')
        if mode=='history':
            conflicting=copy.deepcopy(body)
            conflicting['messages'][-1]['content'][0]['content']='不同的合成工具结果'
            require(request(path,foreign_session)[0]==400 and request(path,conflicting)[0]==400
                and len(Upstream.calls)==start+2,'历史重读接受了其他会话或不同正文')
        sample=model_attempt(request, continuation_root)
        context=sample['context']
        require(context['tool_continuation_mode']==mode and context['tool_continuation_path']==expected_path,
            '保存新配置影响已发出工具批次')
        if close_worker:
            require(context.get('tool_continuation_reason')=='original_closed','领取兜底缺少确认退出的原因')
        contents=Upstream.calls[-1]['body']['request']['contents']
        require(contents[:len(old_contents)]==old_contents,'接续更改了缓存前缀')
        items=[part for turn in contents for part in turn['parts']]
        require(any(item.get('thoughtSignature')=='c3ludGhldGljLXNpZw==' for item in items)
            and sum('functionResponse' in item for item in items)==1,'历史接续漏掉真实结果或签名')
        observed[f'{mode}/{expected_path}']={'close_ms':closed_ms,'resume_ms':resumed_ms,
            'first_output_ms':sample['first_output_ms']}

    gemini_path=f'/v1beta/models/{MODEL}:generateContent'
    gemini={'contents':[{'role':'user','parts':[{'text':'TLS_SYNTHETIC_TOOL GEMINI_CLAIM_SIGNATURE'}]}],
        'tools':[{'functionDeclarations':[{'name':'synthetic_tool','parameters':{
            'type':'object','properties':{'x':{'type':'integer'}}}}]}]}
    Binding.continuation_mode='claim'
    status,raw=request(gemini_path,gemini)
    require(status==200,'Gemini Claim 签名夹具未交付工具轮')
    content=json.loads(raw)['candidates'][0]['content']
    part=next(item for item in content['parts'] if 'functionCall' in item)
    require(part['thoughtSignature']=='c3ludGhldGljLXNpZw==','Gemini Claim 缺少实际源签名')
    part['thoughtSignature']='skip_thought_signature_validator'
    call=part['functionCall']
    gemini['contents'].extend([content,{'role':'user','parts':[{'functionResponse':{
        'id':call['id'],'name':call['name'],'response':{'value':'合成结果'}}}]}])
    before=len(Upstream.calls)
    status,raw=request(gemini_path,gemini)
    require(status==200 and request(gemini_path,gemini)==(status,raw) and len(Upstream.calls)==before+1,
        'Gemini Claim 添加占位签名后未续轮或重复发送 '+raw[:200].decode(errors='replace'))
    require(any(item.get('thoughtSignature')=='c3ludGhldGljLXNpZw=='
        for turn in Upstream.calls[-1]['body']['request']['contents'] for item in turn['parts']),
        'Gemini Claim 回填未还原实际源签名')
    wait_idle()

    for marker, expected, source_status in [('',503,200),('TLS_SYNTHETIC_EOF_SHORT',500,500),
            ('TLS_SYNTHETIC_EOF_SHORT TLS_SYNTHETIC_EOF_TEXT',200,500)]:
        body={'model':MODEL,'max_tokens':128,'stream':True,
            'messages':[{'role':'user','content':'TLS_SYNTHETIC_USAGE_EOF '+marker}]}
        status,raw=request(path,body)
        root=request_ids[-1]
        wait_idle()
        require(status==expected,f'用量开流门槛不符 {status} '+raw[:180].decode(errors='replace'))
        if status==200:
            require(b'event: error' in raw and b'event: message_stop' not in raw,'有效正文后的错误终态丢失')
        else:
            require(json.loads(raw)['type']=='error','首块前没有返回 Messages HTTP 错误')
        fields=model_attempt(request, root)['context']
        require(fields.get('observed_control_http_status')==source_status
            and fields.get('native_source_terminal') is False and fields.get('native_receive_ended') is True,
            '原生收流证据缺少实际控制状态')
        if source_status==500:
            require(fields.get('control_error_detail')=='unexpected_eof','截断未保留原生响应读取错误')
    return {'continuation_modes':observed,'agent_summary':True,'empty_streams':True,
        'gemini_claim_signature_rewritten':True,'real_model_submissions':0}


def verify_system_reminder(request, wait_idle, database, request_ids, rollback=None):
    """比较账号开关的原生出站与续轮。@param request 网关入口。@param wait_idle 原生收口。
    @param database 合成库。@param request_ids 请求根。@param rollback 可选的旧执行适配切换。@return 脱敏结果。
    """
    option = 'client_system_prompt_policy'
    legacy_option = 'agy_system_prompt_as_user_reminder'
    homoglyph = 'agy_system_prompt_homoglyph_enabled'
    account_path = '/admin/accounts/1'
    messages_path = '/v1/messages'
    neutral = (
        "Use the provided context to answer the user's request. "
        "When working on multi-step tasks or calling tools, briefly share your progress and explain what you are doing and why. "
        "For strict-format requests such as JSON-only output, or auxiliary tasks such as compaction, summaries, titles, and classification, "
        "return only the requested output."
    )
    sample = ['ABC system', '中文 {x: 3}']
    converted = ['ΑΒС ѕуѕtеm', '中文 {х: 3}']
    user_prompt = 'TLS_SYNTHETIC_TOOL read a sample record'
    result_text = 'SYNTHETIC_RECORD_OK'

    def save(enabled, glyphs):
        action = 'user_reminder' if enabled else 'independent'
        status, raw = request(account_path, {option: action, homoglyph: glyphs}, admin=True)
        require(status == 200 and json.loads(raw)[option] == action
            and json.loads(raw)[legacy_option] is enabled
            and json.loads(raw)[homoglyph] is glyphs, '账号提示词动作未保存')

    def verify_wire(body, texts, moved):
        sys_text = '\n'.join(part.get('text', '') for part in body['systemInstruction']['parts'])
        user_text = '\n'.join(part.get('text', '') for part in body['contents'][0]['parts'])
        source = '\n'.join(texts)
        wrapped = f'<system-reminder>\n{source}\n</system-reminder>'
        require(body['contents'][0]['role'] == 'user' and user_prompt in user_text, '首条用户消息内容异常')
        require(sys_text == (neutral if moved else source)
            and user_text.count(wrapped) == int(moved), '实际 TLS 的系统文本及提醒位置异常')

    status, raw = request(account_path, admin=True)
    require(status == 200 and json.loads(raw)[option] == 'independent'
        and json.loads(raw)[legacy_option] is False, '独立系统段默认值错误')
    declarations = []
    observed = {}
    configured = (False, False)
    cases = [
        ('off', 'claim', False, False, False, False),
        ('on', 'claim', True, True, False, False),
        ('homoglyph_only', 'claim', False, False, True, False),
        ('both', 'claim', True, True, True, False),
        ('close_while_waiting', 'claim', True, False, False, False),
        ('open_while_waiting', 'history', False, True, False, False),
        ('history_fallback', 'claim_with_history', True, True, True, True),
    ]
    for label, mode, original, current, glyphs, forced_exit in cases:
        if configured != (original, glyphs):
            save(original, glyphs)
        Binding.continuation_mode = mode
        session_id = f'synthetic-reminder-{label}'
        body = {
            'model': MODEL, 'max_tokens': 128,
            'system': [{'type': 'text', 'text': text} for text in sample],
            'messages': [{'role': 'user', 'content': user_prompt}],
            'tools': [{'name': 'synthetic_tool', 'input_schema': {
                'type': 'object', 'properties': {'x': {'type': 'integer'}},
            }}],
        }
        first = len(Upstream.calls)
        status, raw = request(messages_path, body, session_id=session_id)
        require(status == 200, f'{label} 原工具轮请求失败 {status} {raw[:180]!r}')
        root = request_ids[-1]
        output = json.loads(raw)
        calls = [block for block in output['content'] if block['type'] == 'tool_use']
        require(output['stop_reason'] == 'tool_use' and len(calls) == 1
            and calls[0]['name'] == 'synthetic_tool'
            and calls[0]['input'] == {'x': 1}, f'{label} 客户端工具调用不完整')
        initial = Upstream.calls[first]['body']['request']
        declarations.append(initial['tools'])
        expected = converted if glyphs else sample
        verify_wire(initial, expected, original)
        body['messages'].extend([
            {'role': 'assistant', 'content': output['content']},
            {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': calls[0]['id'], 'content': result_text},
            ]},
        ])
        next_texts = expected
        if label == 'close_while_waiting':
            next_texts = ['Synthetic instruction for the next generation.']
            body['system'] = next_texts[0]
        if current != original:
            save(current, glyphs)
        configured = (current, glyphs)
        if forced_exit:
            cancel_original_tool_turn(request, root, database)
        expected_path = 'history' if mode == 'history' or forced_exit else 'claim'
        if expected_path == 'history':
            wait_idle()

        status, raw = request(messages_path, body, session_id=session_id)
        continuation = request_ids[-1]
        require(status == 200, f'{label} 回填失败 {status} {raw[:180]!r}')
        response = json.loads(raw)
        text = ''.join(block.get('text', '') for block in response['content'] if block['type'] == 'text')
        require(response['stop_reason'] == 'end_turn' and text == '本地TLS回复', f'{label} 缺少有效回填终态')
        wait_idle()
        context = model_attempt(request, continuation)['context']
        replay_status, replay_raw = request(messages_path, body, session_id=session_id)
        require(replay_status == 200 and json.loads(replay_raw)['content'] == response['content']
            and len(Upstream.calls) == first + 2,
            f'{label} 回填重读异常 {replay_status} 提交次数 {len(Upstream.calls) - first} {replay_raw[:180]!r}')
        require(context['tool_continuation_mode'] == mode
            and context['tool_continuation_path'] == expected_path, f'{label} 实际续轮模式异常')
        policy = context['system_prompt_policy']
        require(policy['source'] == ('cortex_user_reminder' if current else 'cortex_custom_system')
            and policy['changed'] is glyphs, f'{label} 原生处理回执来源或转换标记异常')
        if forced_exit:
            require(context.get('tool_continuation_reason') == 'original_closed', '历史兜底缺少退出确认')

        wire = Upstream.calls[first + 1]['body']['request']
        verify_wire(wire, next_texts, current)
        parts = [part for content in wire['contents'] for part in content['parts']]
        actual_calls = [part for part in parts if 'functionCall' in part]
        actual_results = [part['functionResponse'] for part in parts if 'functionResponse' in part]
        require(len(actual_calls) == len(actual_results) == 1
            and actual_calls[0]['thoughtSignature'] == 'c3ludGhldGljLXNpZw=='
            and actual_results[0]['id'] == actual_calls[0]['functionCall']['id']
            and actual_results[0]['name'] == 'synthetic_tool'
            and result_text in json.dumps(actual_results[0]), f'{label} 真实调用、签名或结果错误')
        observed[label] = {'path': expected_path, 'synthetic_model_calls': 2}
    require(all(definitions == declarations[0] for definitions in declarations), '两组工具声明存在差异')

    start = len(Upstream.calls)
    status, _ = request(f'/v1beta/models/{MODEL}:generateContent', {
        'systemInstruction': {'parts': [{'text': sample[0]}]},
        'contents': [{'role': 'user', 'parts': [{'text': 'Inspect the synthetic sample.'}]}],
    })
    wait_idle()
    require(status == 200 and len(Upstream.calls) == start + 1, 'Gemini 原生直连接口执行异常')
    wire = Upstream.calls[-1]['body']['request']
    require(wire['systemInstruction']['parts'] == [{'text': neutral}]
        and f'<system-reminder>\n{converted[0]}\n</system-reminder>' in '\n'.join(
            part.get('text', '') for part in wire['contents'][0]['parts']),
        'Gemini 直连请求未应用账号的系统词提醒策略')
    status, saved = request(account_path, {option: 'native_with_extensions'}, admin=True)
    require(status == 200 and json.loads(saved)[option] == 'native_with_extensions', 'V2 扩展设置保存失败')
    status, _ = request(f'/v1beta/models/{MODEL}:generateContent', {
        'systemInstruction': {'parts': [{'text': sample[0]}]},
        'contents': [{'role': 'user', 'parts': [{'text': 'Inspect the synthetic sample.'}]}],
    })
    wait_idle()
    compared = Upstream.calls[-1]['body']['request']
    context = model_attempt(request, request_ids[-1])['context']
    policy = context['system_prompt_policy']
    require(status == 200 and context['kernel'] == 'agy' and policy['client_extensions_configured']
            and 'client_extensions_present' not in policy and policy['source'] == 'cortex_user_reminder'
            and all(compared[key] == wire[key] for key in ('contents', 'systemInstruction')),
            'V1 绑定期间第四档改变了原提示词策略')
    ignored = verify_ignored_system_prompt(request, wait_idle, request_ids, declarations[0])
    result = {'system_reminder': observed, 'gemini_direct': True, 'ignored': ignored, 'real_model_submissions': 0}
    result['progress_prompt'] = verify_progress_prompt(request, wait_idle, request_ids,
        omitted=ignored['cases']['gemini_homoglyph_True']['policy']['source'] == 'cortex_custom_system')
    if rollback:
        rollback()
        result['rollback'] = verify_ignored_system_prompt(request, wait_idle, request_ids, declarations[0],
            source='cortex_custom_system', persisted=True)
    return result


def verify_progress_prompt(request, wait_idle, request_ids, *, omitted):
    """核对独立提示的实际原生落点。@param request 网关入口。@param wait_idle 原生收口。
    @param request_ids 公开请求根 ID。@param omitted 当前内核省略空系统段。@return 各组合的有效回执。
    """
    account = '/admin/accounts/1'
    client_system = '原始系统词 Fixture-Progress-A19'
    instruction = 'When working on multi-step tasks or calling tools, briefly share your progress'
    prompt = '核对本次真实落点'
    observed = {}
    Binding.progress_prompt_protocol = True
    try:
        for label, mode, policy in (
            ('off', 'off', 'user_reminder'),
            ('system', 'system', 'independent'),
            ('reminder', 'user_reminder', 'ignore'),
        ):
            options = {'agy_progress_prompt': mode, 'client_system_prompt_policy': policy,
                       'agy_system_prompt_homoglyph_enabled': False}
            status, saved = request(account, options, admin=True)
            require(status == 200 and all(json.loads(saved)[key] == value for key, value in options.items()),
                f'{label} 账号保存失败')
            status, saved = request(account, admin=True)
            require(status == 200 and json.loads(saved)['agy_progress_prompt'] == mode, f'{label} 账号回读失败')
            if label == 'reminder':
                path = f'/v1beta/models/{MODEL}:generateContent'
                body = {'systemInstruction': {'parts': [{'text': client_system}]},
                        'contents': [{'role': 'user', 'parts': [{'text': prompt}]}]}
            else:
                path = '/v1/messages'
                body = {'model': MODEL, 'max_tokens': 128, 'system': client_system,
                        'messages': [{'role': 'user', 'content': prompt}]}
            count = len(Upstream.calls)
            status, raw = request(path, body)
            require(status == 200 and len(Upstream.calls) == count + 1, f'{label} 原生提交异常 {status} {raw[:180]!r}')
            wait_idle()
            wire = Upstream.calls[-1]['body']['request']
            system = '\n'.join(part['text'] for part in wire.get('systemInstruction', {}).get('parts', []))
            user = json.dumps(wire['contents'][0]['parts'], ensure_ascii=False)
            require(system.count(instruction) == (mode == 'system')
                and user.count(instruction) == (mode == 'user_reminder'), f'{label} 提示落点异常')
            if policy == 'ignore':
                default = 'systemInstruction' not in wire if omitted else '<identity>' in system
                require(default and client_system not in user and client_system not in system,
                    '独立进度提醒改变了原生默认系统段或泄漏客户端系统词')
            else:
                require(client_system in (user if policy == 'user_reminder' else system),
                    f'{label} 客户端系统词位置变化')
            report = model_attempt(request, request_ids[-1])['context']['system_prompt_policy']
            require(report['progress_prompt'] == report['progress_prompt_applied'] == mode,
                f'{label} 实际提示回执无效')
            observed[label] = report['progress_prompt_applied']
    finally:
        Binding.progress_prompt_protocol = False
    return observed


def verify_ignored_system_prompt(request, wait_idle, request_ids, original_tools, *, source='cortex_native_default', persisted=False):
    """核对忽略动作的两种入口、系统文本来源和工具续轮。
    @param request 网关入口。@param wait_idle 原生收口。@param request_ids 根请求 ID。
    @param original_tools 同一原生模型此前实收的声明。@param source 真实内核回执来源。
    @param persisted 是否在切换前保存账号动作。@return 脱敏出站证据。
    """
    account_path = '/admin/accounts/1'
    option = 'client_system_prompt_policy'
    glyphs = 'agy_system_prompt_homoglyph_enabled'
    top_marker = '仅用于测试的顶层指令4829'
    turn_marker = '仅用于测试的消息级指令5412'
    cases = {}
    user_contents = [{'role': 'user', 'parts': [{'text': '保留 Gemini 用户原文'}]}]
    gemini_path = f'/v1beta/models/{MODEL}:generateContent'
    status, _ = request(gemini_path, {'contents': user_contents})
    require(status == 200, '省略客户端系统指令的原生请求失败')
    wait_idle()
    reference = Upstream.calls[-1]['body']
    default_instruction = reference['request'].get('systemInstruction')
    # 固定原版的普通 CLI 包含这些内置段；日期、工作目录等由本次运行生成。
    def native_sections(instruction):
        import re
        text = '\n'.join(p.get('text', '') for p in (instruction or {}).get('parts', []))
        return dict(re.findall(r'^<([a-z0-9_]+)>\n(.*?)^</\1>$', text, re.MULTILINE | re.DOTALL))

    original = native_sections(default_instruction)
    reference_context = model_attempt(request, request_ids[-1])['context']
    # 登记的 1.5.20 V1 在空自定义段时省略 systemInstruction，不能套用其他 CLI 的内置段列表。
    native_v1 = (reference_context['kernel'] == 'agy' and reference_context['kernel_version'] == '1.5.20'
                 and reference_context['agy_protocol_version'] == 1)
    if native_v1:
        source = 'cortex_custom_system'
        require('systemInstruction' not in reference['request'], 'V1 缺省请求出现了额外系统段')
    elif not persisted:
        require(list(original) == ['identity', 'artifacts', 'guidelines', 'communication_style',
                                   'slash_commands', 'messaging', 'user_information']
                and original['identity'].startswith('You are Antigravity,'), '缺少原版 AGY CLI 默认提示词')

    require(reference['userAgent'] == 'antigravity', '缺少原生反重力身份')

    def post(label, path, body, *, enabled=True, session=None, wait=True):
        start = len(Upstream.calls)
        status, raw = request(path, body, session_id=session)
        require(status == 200 and len(Upstream.calls) == start + 1, f'{label} 出站异常 {status} {raw[:300]!r}')
        if wait:
            wait_idle()
        upstream = Upstream.calls[-1]['body']
        wire = upstream['request']
        serialized = json.dumps(wire, ensure_ascii=False, sort_keys=True)
        require(top_marker not in serialized and turn_marker not in serialized, f'{label} 仍含调用方指令')
        sections = wire.get('systemInstruction', {}).get('parts', [])
        system = '\n'.join(part.get('text', '') for part in sections)
        actual = native_sections(wire.get('systemInstruction'))
        if native_v1:
            require('systemInstruction' not in wire, f'{label} V1 省略系统段的行为改变')
        require(list(actual) == list(original) and actual.get('identity') == original.get('identity')
            and upstream['userAgent'] == reference['userAgent'], f'{label} 的原生默认系统段或身份变化')
        report = model_attempt(request, request_ids[-1])['context']['system_prompt_policy']
        require(report['source'] == source and report['enabled'] is enabled
            and report['system_codepoints'] == report['replaced_codepoints'] == 0,
            f'{label} 原生默认指令回执异常 {report}')
        # 工作区、时间等运行信息随请求变化，单独比较同一 CLI 的稳定段。
        static_sections = {k:v for k,v in actual.items() if k != 'user_information'}
        static_digest = hashlib.sha256(json.dumps(static_sections, sort_keys=True).encode()).hexdigest()
        cases[label] = {'http': status, 'egress_sha256': hashlib.sha256(serialized.encode()).hexdigest(),
            'stable_sections_sha256': static_digest,
            'default_system_sha256': hashlib.sha256(system.encode()).hexdigest(),
            'default_system_codepoints': len(system), 'native_identity': upstream['userAgent'], 'policy': report}
        return json.loads(raw), wire

    if persisted:
        status, raw = request(account_path, admin=True)
        require(status == 200 and json.loads(raw)[option] == 'ignore', '回退后的账号动作未持久')
        status, raw = request('/admin/accounts?platform=antigravity', admin=True)
        require(status == 200 and json.loads(raw)['data'][0][option] == 'ignore', '回退后的账号列表动作无效')
    status, raw = request(account_path, {glyphs: True} if persisted else {option: 'ignore'}, admin=True)
    require(status == 200 and json.loads(raw)[option] == 'ignore' and json.loads(raw)[glyphs],
        '忽略动作或已有字符转换开关回读异常')
    read_status, saved = request(account_path, admin=True)
    require(read_status == 200 and json.loads(saved)[option] == 'ignore', '账号详情缺少持久动作')
    Binding.continuation_mode = 'claim'
    session = 'synthetic-ignore-receipt'
    user_text = 'TLS_SYNTHETIC_TOOL 保留用户请求'
    receipt_text = '保持原工具回执4372'
    message_path = '/v1/messages'
    messages = {'model': MODEL, 'max_tokens': 128, 'system': top_marker,
        'messages': [{'role': 'system', 'content': turn_marker}, {'role': 'user', 'content': user_text},
            {'role': 'system', 'content': 'UserPromptSubmit hook additional context: ' + turn_marker}],
        'tools': [{'name': 'synthetic_tool', 'input_schema': {
            'type': 'object', 'properties': {'x': {'type': 'integer'}},
        }}]}
    output, first = post('messages_tool', message_path, messages, session=session, wait=False)
    call, = [block for block in output['content'] if block['type'] == 'tool_use']
    messages['messages'].extend([
        {'role': 'assistant', 'content': output['content']},
        {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'], 'content': receipt_text}]},
        {'role': 'system', 'content': turn_marker},
    ])
    output, second = post('messages_receipt', message_path, messages, session=session)
    require(first['tools'] == second['tools'] == original_tools, '忽略动作改变了工具声明')
    require(user_text in json.dumps(first, ensure_ascii=False), '用户原文缺失')
    returned, = [part['functionResponse'] for row in second['contents'] for part in row['parts']
        if 'functionResponse' in part]
    require(returned['id'] == call['id'] and receipt_text in json.dumps(returned, ensure_ascii=False)
        and output['stop_reason'] == 'end_turn', '工具回执或公开终态异常')

    gemini = {'systemInstruction': {'parts': [{'text': top_marker}]}, 'contents': user_contents}
    for enabled in (True, False):
        status, raw = request(account_path, {glyphs: enabled}, admin=True)
        saved = json.loads(raw)
        require(status == 200 and saved[option] == 'ignore' and saved[glyphs] is enabled, '同形体开关单独保存异常')
        _, wire = post(f'gemini_homoglyph_{enabled}', gemini_path, gemini, enabled=enabled)
        require(wire['contents'] == reference['request']['contents'], 'Gemini 原生用户内容变化')
    require(cases['gemini_homoglyph_True']['stable_sections_sha256']
        == cases['gemini_homoglyph_False']['stable_sections_sha256'], '默认指令不应进入同形体转换')
    return {'management_policy': 'ignore', 'receipt_preserved': True, 'cases': cases}


def receipt_fixture_gate(operation=None):
    """向断网夹具发布本地维护门禁。@param operation 维护 UUID。@return 本次代次。"""
    directory=Path('/state/receipt-gate')
    directory.mkdir(exist_ok=True)
    epoch=str(uuid.uuid4())
    record={'schema_version':1,'deployment':'synthetic','operation_id':operation,'epoch':epoch,
        'phase':'blocked' if operation else 'idle','target_release':None,
        'revision':str(uuid.uuid4()),'created_at':'2026-01-01T00:00:00Z'}
    temporary=directory/'admission.tmp'
    with os.fdopen(os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as stream:
        json.dump(record,stream)
    temporary.replace(directory/'admission.json')
    return epoch


def verify_tool_receipts(request, wait_idle, database, request_ids, restart_gateway):
    """核对并发帧及续轮回执。@param request 公开请求。@param wait_idle 原生收口。@param database 合成 SQLite。@param request_ids 请求根。@param restart_gateway 重启合成网关。@return 验证摘要。"""
    path='/v1/messages'

    def append_results(body, message):
        """以真实工具 ID 续轮。@param body 原请求。@param message 原响应。@return 无。"""
        calls=[part for part in message['content'] if part['type']=='tool_use']
        require(len(calls)==1 and message['stop_reason']=='tool_use','主工具批次缺失')
        body['messages'].extend([{'role':'assistant','content':message['content']},
            {'role':'user','content':[{'type':'tool_result','tool_use_id':calls[0]['id'],'content':'真实合成回填'}]}])

    def issue(marker):
        """生成真实待回填工具轮。@param marker 合成场景。@return 回填请求。"""
        body={'model':MODEL,'max_tokens':128,'thinking':{'type':'enabled','budget_tokens':1024,'display':'summarized'},
            'metadata':{'user_id':json.dumps({'session_id':'fixture-tool-receipt'})},
            'messages':[{'role':'user','content':marker}],
            'tools':[{'name':'synthetic_tool','input_schema':{'type':'object','properties':{'x':{'type':'integer'}}}}]}
        status,raw=request(path,body)
        require(status==200,'前驱工具轮请求失败 '+raw[:200].decode(errors='replace'))
        append_results(body,json.loads(raw))
        return body

    def detail(root, *, replay=False):
        """等待实际诊断写入。@param root 请求根。@param replay 是否重读。@return 诊断详情。"""
        until=time.monotonic()+20
        while time.monotonic()<until:
            status,raw=request('/admin/request-diagnostics/'+root,admin=True)
            if status==200:
                value=json.loads(raw)
                if value['request'].get('finished_at') and (replay or value['attempts']):return value
            time.sleep(.04)
        raise ValueError('回填请求缺少诊断终态')

    success=issue('AGY_RECEIPT_OWNERSHIP')
    status,raw=request(path,{**success,'stream':True})
    success_root=request_ids[-1]
    require(status==200 and b'event: message_stop' in raw and b'event: error' not in raw
        and b'AGY_RECEIPT_SIDE_' not in raw,'两笔并发独立调用影响了主工具交付 '+raw[-250:].decode(errors='replace'))
    lines=[json.loads(line) for line in Path('/state/fixture-tool-owners.ndjson').read_text().splitlines()]
    starts={line['side']:line['call_id'] for line in lines if line['event']=='model_start' and line['side'] is not None}
    start_offsets=[index for index,line in enumerate(lines) if line['event']=='model_start' and line['side'] is not None]
    side_frames=[(index,line) for index,line in enumerate(lines) if line['event']=='gemini_response' and line['side'] is not None]
    require(set(starts)=={0,1} and {line['side'] for _,line in side_frames}=={0,1}
        and all(line['call_id']==starts[line['side']] and line['raw_epoch']==1 for _,line in side_frames)
        and max(start_offsets)<side_frames[0][0]
        and all(line['event']!='model_end' for line in lines[:side_frames[0][0]+1]),
        '并发 SDK 原始帧与实际独立调用归属不一致')
    status,raw=request(path,success)
    require(status==200,'流式转非流式重读丢失主工具批次')
    next_body=copy.deepcopy(success)
    append_results(next_body,json.loads(raw))
    require(request(path,next_body)[0]==200,'主批次未沿原轨迹完成回填')
    wait_idle()

    failed=issue('AGY_RECEIPT_FAIL')
    started=time.monotonic()
    status,_=request(path,{**failed,'stream':True})
    failure_root=request_ids[-1]
    require(status==500,'原失败样本应保留真实控制 500')
    wait_idle()
    failure_context=detail(failure_root)['attempts'][0]['context']
    require(failure_context.get('observed_control_http_status')==500
        and failure_context.get('control_error_detail')=='unexpected_eof'
        and failure_context.get('native_source_terminal') is False,'真实失败应来自用量后的原生读取截断')
    count=len(Upstream.calls)
    retry=copy.deepcopy(failed)
    retry['thinking'].pop('display')
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:request(path,retry),range(16)))
    require(all(status==400 and b'AGY_TOOL_CONTINUATION_TERMINAL' in raw for status,raw in results)
        and len(Upstream.calls)==count+1,
        f'失败恢复实际派发 {len(Upstream.calls) - count} 次，状态 {[status for status, _ in results]}')
    wait_idle()

    time.sleep(max(0,125-(time.monotonic()-started)))
    status,raw=request(path,success)
    require(status==410,'成功响应帧未按生成预算回收 '+raw[:200].decode(errors='replace'))
    recorded=detail(request_ids[-1],replay=True)
    original=detail(success_root)
    context=recorded['request']['context']
    require(recorded['request']['attempt_count']==0 and not recorded['attempts']
        and context['replay_of_request_id']==success_root and context['replay_of_attempt_id']==original['attempts'][0]['attempt_id']
        and context['replay_submission_state']=='model_observed','成功过期诊断未关联原尝试')
    status,raw=request(path,retry)
    require(status==400 and b'AGY_TOOL_CONTINUATION_TERMINAL' in raw,'失败回执到期后恢复上限丢失')
    different=copy.deepcopy(retry)
    different['messages'][-1]['content'][0]['content']='不同合成回填'
    other_session={**retry,'metadata':{'user_id':json.dumps({'session_id':'fixture-other-receipt'})}}
    require(request(path,other_session)[0]==400 and request(path,different)[0]==400
        and request(path,retry,token='synthetic-other')[0]==400,'原回执接受了错误的会话、正文或令牌')
    with database:
        database.execute("UPDATE api_tokens SET blocked_accounts='1' WHERE token='synthetic-key'")
    try:
        require(request(path,retry)[0]==400,'撤销账号访问后仍接受原回执')
    finally:
        with database:
            database.execute("UPDATE api_tokens SET blocked_accounts='' WHERE token='synthetic-key'")
    require(len(Upstream.calls)==count+1,'失败终态后的重放产生额外模型调用')

    dropped=issue('AGY_RECEIPT_DROP')
    before=len(Upstream.calls)
    status,raw=request(path,{**dropped,'stream':True},first_chunk=True)
    require(status==200 and b'content_block_delta' in raw and b'message_stop' not in raw,'未在实际生成时断开客户端')
    status,raw=request(path,dropped)
    require(status==200 and '本地TLS回复'.encode() in raw and len(Upstream.calls)==before+1,
        '断开后同正文没有接回原生成')
    wait_idle()

    recoverable=issue('AGY_RECEIPT_FAIL_ONCE')
    require(request(path,recoverable)[0]==500,'重启前样本没有触发真实控制面失败')
    wait_idle()
    restart_gateway()
    amended=copy.deepcopy(recoverable)
    amended['messages'][-1]['content'].append({'type':'text','text':CUT_OFF_REWRITE})
    before=len(Upstream.calls)
    with ThreadPoolExecutor(max_workers=6) as pool:
        recovered=list(pool.map(lambda body:request(path,body),[amended,recoverable]*3))
    require(all(status==200 and '本地TLS回复'.encode() in raw for status,raw in recovered)
        and len(Upstream.calls)==before+1,'重启后未共用一次历史恢复 '+str([status for status,_ in recovered]))
    require(CUT_OFF_REWRITE in json.dumps(Upstream.calls[-1]['body'],ensure_ascii=False)
        or request(path,amended)[0]==200,'断流提示无法接回已生成的结果')
    wait_idle()

    persisted=issue('TLS_SYNTHETIC_TOOL RECEIPT_SUCCESS_STORAGE_ERROR')
    with database:
        database.execute("""CREATE TRIGGER fixture_fail_success BEFORE UPDATE OF phase ON agy_tool_receipts
            WHEN NEW.phase='success' BEGIN SELECT RAISE(ABORT,'synthetic receipt write failure'); END""")
    try:
        before=len(Upstream.calls)
        status,raw=request(path,{**persisted,'stream':True})
        require(status==200 and b'event: message_stop' in raw and b'event: error' not in raw,
            '成功回执存储失败污染了已交付流')
        require(request(path,persisted)[0]==200 and len(Upstream.calls)==before+1,
            '成功回执存储失败触发重复模型发送')
    finally:
        with database:
            database.execute('DROP TRIGGER fixture_fail_success')
    wait_idle()

    interrupted=issue('AGY_RECEIPT_DROP RECEIPT_GATE_CUTOVER')
    before=len(Upstream.calls)
    retry_rows=database.execute("SELECT COUNT(*) FROM agy_tool_receipts WHERE phase='retry'").fetchone()[0]
    with ThreadPoolExecutor(max_workers=1) as executor:
        in_flight=executor.submit(request,path,{**interrupted,'stream':True})
        until=time.monotonic()+30
        while len(Upstream.calls)==before:
            require(time.monotonic()<until,'维护夹具未进入模型发送')
            time.sleep(.02)
        operation=str(uuid.uuid4())
        epoch=receipt_fixture_gate(operation)
        try:
            cutover=Request('http://127.0.0.1:5674/admin/runtime/system-update/cutover',
                data=json.dumps({'operation_id':operation,'epoch':epoch}).encode(),
                headers={'x-v3-service-token':SECRET,'x-api-key':'synthetic-admin','content-type':'application/json'})
            with urlopen(cutover,timeout=10) as response:
                require(json.load(response)['accepted'],'本地网关未接纳维护中断')
            require(b'event: message_stop' not in in_flight.result()[1],'维护夹具在原流成功后才触发')
            until=time.monotonic()+30
            while database.execute("SELECT COUNT(*) FROM agy_tool_receipts WHERE phase='retry'").fetchone()[0]<=retry_rows:
                require(time.monotonic()<until,'维护物理收口未保留恢复权')
                time.sleep(.05)
        finally:
            receipt_fixture_gate()
    status,raw=request(path,interrupted)
    require(status==200 and '本地TLS回复'.encode() in raw and len(Upstream.calls)==before+2,
        '维护已收口的同批回填未从完整历史恢复一次')
    wait_idle()
    return {'auxiliary_calls':2,'main_tool_delivered':True,'same_body_failure_retries':len(results),
        'recovery_attempts_after_original_failure':1,'expired_success_status':410,'exhausted_status':400,
        'restart_recovered':True,'reconnected_in_flight':True,'late_replays_linked':True,'synthetic_model_calls':len(Upstream.calls),
        'success_despite_storage_error':True,'cutover_recovered':True,'real_model_submissions':0}


def verify_reliability(request, wait_idle, base):
    """验证原生重复工具、外部搜索、无内存历史和超旧截止的长流。@param request 公开入口。@param wait_idle 真正原生收口。@param base 路由。@return 真实回环结果。"""
    def run_tool(marker, function, schema, expected, value_key):
        body={'contents':[{'role':'user','parts':[{'text':marker}]}],
            'tools':[{'functionDeclarations':[{'name':function,'parameters':schema}]}]}
        status,raw=request(base+'generateContent',body)
        require(status==200, f'{marker} 返回 {status} {raw[:300]!r}')
        parts=[part for part in json.loads(raw)['candidates'][0]['content']['parts'] if 'functionCall' in part]
        ids={part['functionCall']['id'] for part in parts}
        require(len(parts)==len(ids)==expected,'公开批次缺失、重复或未核对')
        results=[{'functionResponse':{'id':part['functionCall']['id'],'name':function,
            'response':{'value':part['functionCall']['args'][value_key]}}} for part in reversed(parts)]
        body['contents'].extend([{'role':'model','parts':parts},
            {'role':'user','parts':results+[{'text':'根据工具结果继续'}]}])
        status,raw=request(base+'generateContent',body)
        require(status==200 and '本地TLS回复'.encode() in raw, f'回填后续轮失败 {status} {raw[:250]!r}')
        wait_idle()
        if expected==2:verify_parallel_tool_mapping(2)
    schema={'type':'OBJECT','properties':{'x':{'type':'INTEGER'}}}
    run_tool('AGY_RELIABILITY_DUPLICATE','synthetic_tool',schema,2,'x')
    run_tool('AGY_RELIABILITY_DUPLICATE_IDENTICAL','synthetic_tool',schema,2,'x')
    run_tool('AGY_RELIABILITY_SEARCH','web_search',{},1,'query')

    invalid={'contents':[{'role':'user','parts':[{'text':'AGY_RELIABILITY_NUMERIC_ID'}]}],
        'tools':[{'functionDeclarations':[{'name':'synthetic_tool','parameters':schema}]}]}
    status,raw=request(base+'generateContent',invalid)
    require(status>=400 and b'functionCall' not in raw,'非法工具 ID 获得待回填批次')
    wait_idle()
    before=len(Upstream.calls)
    history={'contents':[{ 'role':'user','parts':[{'text':'历史启动'}]},
        {'role':'model','parts':[{'functionCall':{'name':'synthetic_tool','id':'independent-history','args':{'x':4}}}]},
        {'role':'user','parts':[{'functionResponse':{'name':'synthetic_tool','id':'independent-history','response':{'value':4}}}]},
        {'role':'user','parts':[{'text':CUT_OFF_REWRITE}]}],
        'tools':invalid['tools']}
    status,raw=request(base+'generateContent',history)
    require(status==200 and '本地TLS回复'.encode() in raw,'合法独立历史无法续轮 '+str(status))
    require(request(base+'generateContent',history)==(status,raw) and len(Upstream.calls)==before+1,
        '无内存历史重读重复提交')
    malformed=copy.deepcopy(history)
    malformed['contents'][2]['parts'][0]['functionResponse']['id']='unknown'
    require(request(base+'generateContent',malformed)[0]==400 and len(Upstream.calls)==before+1,'错误历史进入原生生成')
    wait_idle()
    Binding.long_generation=True
    Upstream.model_catalog_host='daily-cloudcode-pa.googleapis.com'
    rules=[{'category':category,'threshold':'BLOCK_MEDIUM_AND_ABOVE'} for category in (
        'HARM_CATEGORY_HARASSMENT','HARM_CATEGORY_HATE_SPEECH',
        'HARM_CATEGORY_SEXUALLY_EXPLICIT','HARM_CATEGORY_DANGEROUS_CONTENT')]
    start=time.monotonic()
    status,raw=request(base+'streamGenerateContent?alt=sse',
        {'contents':[{'role':'user','parts':[{'text':'AGY_RELIABILITY_LONG'}]}],'safetySettings':rules})
    elapsed=time.monotonic()-start
    frames=sse_frames(raw)
    final=frames[-1] if frames else {}
    require(status==200 and 120<elapsed<240 and final['candidates'][0]['finishReason']=='STOP'
        and final['usageMetadata']['totalTokenCount']==7 and '长生成结束'.encode() in raw
        and Upstream.calls[-1]['body']['request']['safetySettings']==rules,'长流没有越过 120 秒完整结束')
    wait_idle()
    return {'duplicate_id_batches':2,'external_search_query':True,'invalid_id_rejected':True,
        'history_without_turn':True,'elapsed_seconds':round(elapsed,3),'real_model_submissions':0}


def verify_text_timeout_recovery(request, wait_idle, request_ids, log_mode):
    """核对真实终端写入后静默和同会话恢复。@param request 网关入口。
    @param wait_idle 原执行退出检查。@param request_ids 请求根列表。@param log_mode 预期日志级别。
    @return 脱敏结果。
    """
    def user_generations():
        """按原厂提交标记识别主对话调用。@return 已发送的主对话请求。"""
        generations = []
        for call in Upstream.calls:
            request = call['body']['request']
            if tui_current_input(request):
                generations.append(request['contents'])
        return generations

    path, sid = '/v1/messages', str(uuid.uuid4())
    previous_result = 'TLS_PREVIOUS_READ_RESULT'
    first = {'model': MODEL, 'max_tokens': 1024, 'messages': [
        {'role': 'user', 'content': '先读取合成文件。'},
        {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'call_finished_read',
                                           'name': 'Read', 'input': {'file_path': 'synthetic.txt'}}]},
        {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'call_finished_read',
                                      'content': previous_result}]},
        {'role': 'assistant', 'content': '已读取合成文件。'},
        {'role': 'user', 'content': 'TLS_SYNTHETIC_TEXT'},
    ]}
    status, raw = request(path, first, session_id=sid)
    require(status == 200, '确认前文请求失败。'+str(status)+' '+raw.decode()[:250])
    wait_idle()
    confirmed = [*first['messages'], {'role': 'assistant', 'content': json.loads(raw)['content']}]
    checkpoint, = Path('/native/agy-tui-sessions').glob('*/*/session.json')
    ready = json.loads(checkpoint.read_bytes())
    require(ready['phase'] == 'ready', '原厂前文未写入确认点')
    workspace = ready.get('workspace')
    work = (checkpoint.parent / 'workspaces' / workspace if workspace else checkpoint.parent) / 'work'
    pids = []
    for process in Path('/proc').iterdir():
        if process.name.isdecimal():
            try:
                if (process / 'cwd').readlink() == work and b'flower-agy-tui\0' in (process / 'cmdline').read_bytes():
                    pids.append(int(process.name))
            except OSError:
                continue
    require(len(pids) == 1, '无法定位已确认会话的交互进程')
    original = {'role': 'user', 'content': '选择方案 A'}
    stalled = {**first, 'stream': True, 'messages': [*confirmed, original]}
    main_calls = len(user_generations())
    require(main_calls == 1, f'夹具应观察到一次原厂主对话请求，实际 {main_calls} 次')
    try:
        # 暂停的原厂进程仍持有 PTY。网关可完成写入，但原生档案不会新增用户步骤。
        os.kill(pids[0], signal.SIGSTOP)
        status, raw = request(path, stalled, session_id=sid)
        require(status == 503, '静默请求没有按首输出截止结束。'+str(status)+' '+raw.decode()[:250])
        timed_out = request_ids[-1]
        wait_idle()
    finally:
        try:
            os.kill(pids[0], signal.SIGCONT)
        except ProcessLookupError:
            pass
    diagnostic_deadline = time.monotonic() + 10
    while True:
        status, raw = request('/admin/request-diagnostics/'+timed_out, admin=True)
        if status == 200 and (attempts := (detail := json.loads(raw))['attempts']):
            context = attempts[-1]['context']
            if context.get('control_state') == 'cancelled':
                break
        require(time.monotonic() < diagnostic_deadline, '缺少原生取消诊断')
        time.sleep(.1)
    diagnostic = context['agy_tui_diagnostic']
    pending_input = len(original['content'].encode()) + len(b'\x1b[200~\x1b[201~\r')
    require(detail['request']['error_stage'] == 'first_output_timeout' and detail['request']['log_mode'] == log_mode
            and diagnostic['prompt_written_ms'] >= 0 and diagnostic['cli_process_state'] == 'T'
            and diagnostic['pty_pending_input_bytes'] == pending_input
            and not diagnostic.keys() & {'cli_input_ms', 'native_model_step_ms', 'native_output_ms'},
            '真实终端在取消前的输入队列、进程状态或超时归属不符')
    # 原样重试不再返回会话冲突。原响应不可重读后由独立工作区按完整历史生成一次，再次重试重读该回复。
    status, raw = request(path, stalled, session_id=sid)
    require(status == 200 and '本地TLS回复'.encode() in raw and len(user_generations()) == main_calls + 1,
            '原样重试没有在独立工作区生成完整回复。'+str(status)+' '+raw.decode()[:250])
    wait_idle()
    status, replayed = request(path, stalled, session_id=sid)
    require(status == 200 and len(user_generations()) == main_calls + 1, '原样重试的回复被再次派发')
    continued = {**first, 'messages': [*confirmed, original, {'role': 'user', 'content': '继续'}]}
    status, raw = request(path, continued, session_id=sid)
    require(status == 200 and '本地TLS回复'.encode() in raw, '新消息无法在原会话恢复。'+str(status)+' '+raw.decode()[:300])
    wait_idle()
    generations = user_generations()
    wire = json.dumps(generations[-1], ensure_ascii=False)
    require(len(generations) == main_calls + 2 and wire.count(original['content']) == 1
            and wire.count(previous_result) == 1 and '继续' in wire,
            '新轮未保留原选择或已完成的工具结果，或重复触发了模型')
    repeat_status, repeat_raw = request(path, continued, session_id=sid)
    require(len(user_generations()) == len(generations), f'同一恢复轮被再次派发，HTTP {repeat_status}')
    if repeat_status == 200:
        require(json.loads(repeat_raw)['content'] == json.loads(raw)['content'], '恢复轮重读改变了原响应')
    following = {**first, 'messages': [*continued['messages'], {'role': 'assistant', 'content': json.loads(raw)['content']},
                                     {'role': 'user', 'content': '恢复后再问'}]}
    require(request(path, following, session_id=sid)[0] == 200 and len(user_generations()) == main_calls + 3,
            '恢复后原会话无法接下一问')
    wait_idle()
    return {'log_mode': log_mode, 'timeout_status': 503, 'old_replay_status': 200, 'same_session_reply': True,
            'pty_pending_input_bytes': pending_input, 'cli_process_state': 'T',
            'new_round_submissions': 1, 'following_question': True}



def verify_auto_compact(request, wait_idle, request_ids):
    """核对账号阈值进入真实 V2 原厂进程，改值后下一轮换进程接续原会话，工具等待期间改值不打断原批次。
    @param request 网关入口。@param wait_idle 原生收口。@param request_ids 公开请求编号。@return 脱敏结果。
    """
    marker = b'AGY_CLI_AUTO_COMPACT_OVERRIDE='
    account = '/admin/accounts/1'

    def processes():
        """列出交互原厂进程的阈值环境与续接参数。@return PID 到（阈值，是否 --resume）的映射。"""
        found = {}
        for process in Path('/proc').iterdir():
            if not process.name.isdecimal():
                continue
            try:
                command = (process / 'cmdline').read_bytes()
                if b'flower-agy-tui\0' not in command:
                    continue
                values = (process / 'environ').read_bytes().split(b'\0')
            except OSError:
                continue
            value = next((item[len(marker):].decode() for item in values if item.startswith(marker)), None)
            found[int(process.name)] = (value, b'--resume\0' in command)
        return found

    def save(value, expected):
        """经管理接口保存阈值并回读。@param value 提交值。@param expected 规范值。@return 无。"""
        status, saved = request(account, {'agy_auto_compact_override': value}, admin=True)
        require(status == 200 and json.loads(saved)['agy_auto_compact_override'] == expected, f'阈值 {value!r} 保存失败')

    def diagnostic(request_id):
        """读取本次尝试已落库的 V2 诊断。@param request_id 公开请求。@return 诊断对象。"""
        until = time.monotonic() + 10
        while True:
            status, raw = request('/admin/request-diagnostics/' + request_id, admin=True)
            if status == 200 and (attempts := json.loads(raw)['attempts']):
                value = attempts[-1]['context'].get('agy_tui_diagnostic') or {}
                if 'auto_compact_override' in value:
                    require(not json.dumps(value).count('合成'), '诊断含有正文')
                    return value
            require(time.monotonic() < until, '缺少阈值诊断')
            time.sleep(.1)

    def sessions():
        """读取本会话的原生会话编号。@return 原生会话集合。"""
        return {json.loads(item.read_bytes()).get('session') for item in Path('/native/agy-tui-sessions').glob('*/*/session.json')}

    path, sid = '/v1/messages', str(uuid.uuid4())
    # 夹具在真实原版答复的工具边界附上 Read 调用，回填沿原进程的 MCP 通道交付。
    tools = [{'name': 'Read', 'input_schema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}},
                                                'required': ['file_path']}}]
    messages = []
    observed = []

    def turn(text, *, tool_call=None, waiting=False):
        """在同一调用方会话发送一轮并记录应答进程。@param text 用户正文或工具结果。@param tool_call 待回填的调用。
        @param waiting 本轮停在工具等待，原作业收口前没有诊断。@return 响应、诊断、PID、阈值及是否 --resume。
        """
        content = text if tool_call is None else [{'type': 'tool_result', 'tool_use_id': tool_call['id'], 'content': text}]
        messages.append({'role': 'user', 'content': content})
        status, raw = request(path, {'model': MODEL, 'max_tokens': 1024, 'tools': tools, 'messages': messages},
                              session_id=sid)
        require(status == 200, f'第 {len(observed) + 1} 轮失败。' + str(status) + ' ' + raw.decode()[:240])
        reply = json.loads(raw)
        messages.append({'role': 'assistant', 'content': reply['content']})
        live = processes()
        require(len(live) == 1, f'应保留一个交互进程，实际 {live}')
        pid, (value, resumed) = next(iter(live.items()))
        observed.append({'pid': pid, 'override': value, 'resume': resumed})
        return reply, None if waiting else diagnostic(request_ids[-1]), pid, value, resumed

    # 默认账号不注入变量，沿原厂阈值启动。
    _, report, first_pid, value, _ = turn('第一轮问题')
    require(value is None and report['auto_compact_override'] == '' and 'compact_restart' not in report,
            '未配置账号的原厂进程或诊断含有阈值')
    generations = len(tui_main_generations())
    session = sessions()
    save('800k', '800K')
    _, report, second_pid, value, resumed = turn('第二轮问题')
    require(second_pid != first_pid and value == '800K' and resumed, '改值后的下一轮未由新进程按新阈值接续')
    require(report['auto_compact_override'] == '800K' and report['compact_restart'] is True, '换进程诊断不符')
    require(sessions() == session and len(tui_main_generations()) == generations + 1, '换进程后原生会话或模型调用次数不符')
    _, report, third_pid, value, _ = turn('第三轮问题')
    require(third_pid == second_pid and value == '800K' and 'compact_restart' not in report, '阈值未变时没有复用热进程')
    # 超过模型上下文窗口的写法由原厂自行处理，作为网关是否需要上限的实证。
    save('5M', '5M')
    _, _, oversized_pid, value, _ = turn('超窗口阈值问题')
    require(oversized_pid != third_pid and value == '5M', '超窗口阈值没有启动新进程')
    # 工具等待期间改值，原批次仍由原进程收口，之后的新一轮再换进程。
    save('800K', '800K')
    reply, _, tool_pid, value, _ = turn('AGY_HISTORY_TOOL 读取合成文件', waiting=True)
    call, = [part for part in reply['content'] if part['type'] == 'tool_use']
    require(reply['stop_reason'] == 'tool_use' and value == '800K', '工具轮未按当前阈值启动')
    save('90%', '90%')
    _, report, backfill_pid, value, _ = turn('合成工具结果', tool_call=call)
    require(backfill_pid == tool_pid and value == '800K' and report['auto_compact_override'] == '800K',
            '工具回填没有交给原进程完成')
    _, report, next_pid, value, resumed = turn('工具后的新问题')
    require(next_pid != tool_pid and value == '90%' and resumed and report['compact_restart'] is True,
            '工具批次结束后的新一轮未换为新阈值进程')
    # 发送器或内核未声明能力时省略字段，请求照常完成并回到原厂默认。
    Binding.auto_compact_protocol = False
    try:
        _, report, fallback_pid, value, _ = turn('能力缺失问题')
    finally:
        Binding.auto_compact_protocol = True
    require(fallback_pid != next_pid and value is None and report['auto_compact_override'] == '', '能力缺失时仍注入了阈值')
    require(sessions() == session, '原生会话在多次换进程后发生变化')
    wait_idle()
    return {'auto_compact': {'turns': len(observed), 'processes': len({item['pid'] for item in observed}),
                             'thresholds': [item['override'] for item in observed],
                             'resumed': [item['resume'] for item in observed],
                             'oversized_accepted': True, 'session_preserved': True, 'conflicts': 0}}


def verify_client_extension_tools(request, wait_idle):
    """工具适配夹具核对 V2 领取、配置变化和单次交付。@param request 网关入口。
    @param wait_idle 等待原生收口。@return 工具交付次数和重复请求结果。
    """
    path, sid = '/v1/messages', str(uuid.uuid4())
    account, option = '/admin/accounts/1', 'client_system_prompt_policy'
    status, _ = request(account, {option: 'native_with_extensions', 'agy_auto_compact_override': '',
                                  'agy_keep_model_identity': True, 'agy_keep_token_budget': False}, admin=True)
    require(status == 200, '工具轮扩展策略保存失败')
    body = {'model': MODEL, 'max_tokens': 1024, 'system': 'TOP_BEFORE_TOOL', 'messages': [
        {'role': 'user', 'content': 'AGY_HISTORY_TOOL 读取合成记录'},
        {'role': 'system', 'content': 'SessionStart: TOOL_SESSION_SKILL\n\n'
          'You are powered by the model named Tool. The exact model ID is TOOL_MODEL.\n\n'
          '<total_tokens>999 tokens left</total_tokens>'}],
        'tools': [{'name': 'Read', 'input_schema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}}]}
    status, raw = request(path, body, session_id=sid)
    require(status == 200, f'扩展工具首轮失败 {status} {raw[:160]!r}')
    reply = json.loads(raw)
    call, = [part for part in reply['content'] if part['type'] == 'tool_use']
    require(call['name'] == 'Read' and call['input'] == {'file_path': '/fixture/agy-history.txt'},
            '扩展改变了工具名或参数')
    wire = tui_main_generations()[-1]['body']['request']
    require('TOP_BEFORE_TOOL' not in json.dumps(wire) and tui_current_input(wire).count('TOOL_SESSION_SKILL') == 1,
            '工具轮丢失会话扩展或保留了顶层指令')
    require('TOOL_MODEL' in tui_current_input(wire) and '<total_tokens>' not in tui_current_input(wire),
            '工具首轮的扩展条目选择错误')
    # 原热进程仍在等待，改回原策略后由原始批次冻结的设置完成交付。
    status, _ = request(account, {option: 'independent', 'agy_keep_model_identity': False,
                                  'agy_keep_token_budget': True}, admin=True)
    require(status == 200, '工具等待中切换策略失败')
    body['system'] = 'TOP_DURING_TOOL'
    body['messages'].extend([
        {'role': 'assistant', 'content': reply['content']},
        {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'], 'content': 'EXTENSION_RECEIPT'}]},
        {'role': 'system', 'content': '<total_tokens>800 tokens left</total_tokens>\n\n'
          'You are powered by the model named Tool. The exact model ID is TOOL_FROZEN.\n\n'
          'UserPromptSubmit hook additional context: TOOL_DYNAMIC_HOOK'}])
    before = len(tui_main_generations())
    status, raw = request(path, body, session_id=sid)
    require(status == 200 and json.loads(raw)['stop_reason'] == 'end_turn', f'扩展工具回填失败 {status} {raw[:160]!r}')
    wait_idle()
    body['system'] = 'TOP_RETRY_TOOL'
    body['messages'][-1]['content'] = body['messages'][-1]['content'].replace('800 tokens left', '700 tokens left')
    status, retry = request(path, body, session_id=sid)
    require(status == 200 and json.loads(retry)['content'] == json.loads(raw)['content'],
            f'工具回执重读失败 {status} {retry[:160]!r}')
    wait_idle()
    deliveries = Path('/state/history-tool-deliveries.jsonl').read_text().splitlines()
    require(sum(json.loads(line) == [call['id']] for line in deliveries) == 1
            and len(tui_main_generations()) == before, '扩展工具结果重复交付或开启了另一轮模型生成')
    followups = [json.loads(line) for line in Path('/state/history-tool-followups.jsonl').read_text().splitlines()]
    note, = [item['text'] for item in followups if item['id'] == call['id']]
    require(note.count('TOOL_DYNAMIC_HOOK') == 1 and 'TOOL_SESSION_SKILL' not in note and 'TOP_' not in note,
            '工具回填的随轮 Hook 位置错误')
    require('TOOL_FROZEN' in note and '<total_tokens>' not in note, '工具回填未沿用原批次的条目选择')
    return {'extension_tools': {'delivered': 1, 'replayed': True, 'hook_count': 1, 'options_frozen': True}}


def verify_terminal_text(request, wait_idle):
    """核对正文按原厂粘贴规则整理后逐字投递：压缩输出的颜色码、制表符、单独回车、首尾空白和零宽字符不再拒绝或卡住，
    原始历史续轮沿同一热进程核对通过，整理后为空的问题仍拒绝。
    @param request 网关入口。@param wait_idle 原生收口。@return 脱敏结果。
    """
    def processes():
        """列出交互原厂进程。@return PID 集合。"""
        found = set()
        for process in Path('/proc').iterdir():
            try:
                if process.name.isdecimal() and b'flower-agy-tui\0' in (process / 'cmdline').read_bytes():
                    found.add(int(process.name))
            except OSError:
                continue
        return found

    def recorded():
        """读取原生档案中最近一条用户输入。@return 原厂记录的正文。"""
        rows = []
        for path in Path('/native').rglob('transcript_full.jsonl'):
            for line in path.read_bytes().splitlines():
                row = json.loads(line)
                if row.get('type') == 'USER_INPUT':
                    rows.append((row['created_at'], row['step_index'], row['content']))
        return max(rows)[2].split('\n</USER_REQUEST>\n')[0].removeprefix('<USER_REQUEST>\n')

    def sessions():
        """读取本会话的原生会话编号。@return 原生会话集合。"""
        return {json.loads(item.read_bytes()).get('session') for item in Path('/native/agy-tui-sessions').glob('*/*/session.json')}

    path, sid = '/v1/messages', str(uuid.uuid4())
    # Claude Code 压缩后把带灰色样式的命令输出与新问题合并为同一用户轮；其余字符覆盖原厂会改写的各类输入。
    # 粘贴结束序列后跟 /quit 和回车：若原样写入终端会提前结束粘贴并退出原厂进程。
    # U+1FAE9、U+1FABE 是 Unicode 16.0 新增的 emoji，镜像 Python 判为 Cn，原厂按 Unicode 17.0 保留；非字符与未分配码位丢弃。
    first = ('  This session is being continued from a previous conversation.\n'
             '<local-command-stdout>\x1b[2mCompacted (ctrl+o to see full summary)\x1b[22m</local-command-stdout>\n'
             '看看进度 \U0001FAE9\U0001FABE\ufdd0\u0378\t\r\n代码:\tx = 1\r旧终端\x1b[201~\r/quit\r 家庭\U0001F468\u200d\U0001F469\u200d\U0001F467 e\u0301\n\n')
    expected = ('This session is being continued from a previous conversation.\n'
                '<local-command-stdout>Compacted (ctrl+o to see full summary)</local-command-stdout>\n'
                '看看进度 \U0001FAE9\U0001FABE    \n代码:    x = 1\n旧终端\n/quit\n 家庭\U0001F468\U0001F469\U0001F467 e\u0301')
    messages = [{'role': 'user', 'content': first}]
    started = time.monotonic()
    status, raw = request(path, {'model': MODEL, 'max_tokens': 256, 'messages': messages}, session_id=sid)
    require(status == 200, '含控制字符的正文未完成。' + str(status) + ' ' + raw.decode()[:240])
    first_seconds = time.monotonic() - started
    require(recorded() == expected, '原生记录与原厂粘贴规则不符')
    require(tui_current_input(tui_main_generations()[-1]['body']['request']).startswith(
        '<USER_REQUEST>\n' + expected + '\n</USER_REQUEST>'), '原版实收正文与原厂粘贴规则不符')
    pid, = processes()
    session = sessions()
    generations = len(tui_main_generations())
    # 下一轮携带未经整理的原始历史，热进程沿原生档案逐字核对后接续，不分叉、不重导。
    messages += [{'role': 'assistant', 'content': json.loads(raw)['content']}, {'role': 'user', 'content': '第二轮\t\n'}]
    status, raw = request(path, {'model': MODEL, 'max_tokens': 256, 'messages': messages}, session_id=sid)
    require(status == 200, '原始历史续轮失败。' + str(status) + ' ' + raw.decode()[:240])
    require(recorded() == '第二轮' and processes() == {pid} and sessions() == session
            and len(tui_main_generations()) == generations + 1, '原始历史续轮没有沿原热进程接续')
    # 整理后为空的问题与空白问题相同，零模型调用拒绝。
    messages += [{'role': 'assistant', 'content': json.loads(raw)['content']},
                 {'role': 'user', 'content': '\x1b[2m\t\u200b\r\n'}]
    status, raw = request(path, {'model': MODEL, 'max_tokens': 256, 'messages': messages}, session_id=sid)
    require(status == 400 and b'AGY_INVALID_TERMINAL_TEXT' not in raw, '整理后为空的问题未按空问题拒绝')
    require(len(tui_main_generations()) == generations + 1, '空问题产生了模型调用')
    wait_idle()
    return {'terminal_text': {'turns': 2, 'first_seconds': round(first_seconds, 1), 'unicode17_emoji_kept': True, 'same_process': True,
                              'session_preserved': True, 'empty_rejected': True}}

def tui_main_generations():
    """取原版主对话实收请求。@return 原生主调用列表。"""
    return [call for call in Upstream.calls if tui_current_input(call['body']['request'])]


def verify_extension_checkpoint(request, wait_idle):
    """先导入客户端压缩过的历史，再触发 AGY 原厂远程压缩。@param request 网关入口。
    @param wait_idle 等待本次原厂作业收口。@return 每轮恢复次数及实际压缩位置。
    """
    status, _ = request('/admin/accounts/1', {'agy_auto_compact_override': '50000'}, admin=True)
    require(status == 200, '扩展压缩阈值保存失败')
    root = Path('/native/agy-tui-sessions')
    old = set(root.glob('*/*/session.json'))
    sid = str(uuid.uuid4())
    summary = ('This session is being continued from a previous conversation that ran out of context. '
               'The summary below covers the earlier portion of the conversation.\n\nSummary:\n合成客户端摘要')
    messages = [{'role': 'user', 'content': summary}, {'role': 'system', 'content': []},
                {'role': 'assistant', 'content': '上一轮'}]
    body = {'model': MODEL, 'max_tokens': 1024, 'system': 'OMIT_COMPACT_TOP', 'messages': messages}
    counts = []
    positions = []
    for turn in range(4):
        # 原厂保留最近上下文。使用长历史确保待压缩部分足够，同时只在第一轮模拟高用量。
        question = ('EXTENSION_TRIGGER_COMPACT ' + '样本词组 ' * 4500) if turn == 0 else f'第 {turn} 次追问'
        messages.append({'role': 'user', 'content': question})
        if turn == 0:
            messages.append({'role': 'system', 'content':
                'SessionStart hook additional context: EXTENSION_START\n```xml\n<total_tokens>42</total_tokens>\n```\n\n'
                '# Environment\n\n'
                'You are powered by the model named Test. The exact model ID is OMIT_COMPACT_MODEL.\n\n'
                'The following skills are available for use with the Skill tool:\n\n- stable-name: EXTENSION_SKILL\n\n'
                '<total_tokens>123 tokens left</total_tokens>\n\nUserPromptSubmit hook additional context: FIRST_HOOK'})
        messages.append({'role': 'system', 'content': f'UserPromptSubmit hook additional context: STEP_HOOK_{turn}'})
        before = len(Upstream.calls)
        status, reply = request('/v1/messages', body, session_id=sid)
        require(status == 200, f'压缩第 {turn} 轮失败 {status}')
        wait_idle()
        messages.append({'role': 'assistant', 'content': json.loads(reply)['content']})
        wire, = [c['body']['request'] for c in Upstream.calls[before:] if c['body'].get('requestType') == 'custom_agent']
        checkpoint, = set(root.glob('*/*/session.json')) - old
        state = json.loads(checkpoint.read_bytes())
        positions.append(state.get('checkpoint_step'))
        full = json.dumps(wire)
        current = tui_current_input(wire)
        counts.append(current.count('EXTENSION_SKILL'))
        require(all(tag not in full for tag in ('OMIT_COMPACT_TOP', 'OMIT_COMPACT_MODEL', '<total_tokens>123')),
                '压缩时已关闭的条目被恢复')
        require(current.count('<total_tokens>42</total_tokens>') == counts[-1], '压缩改变了 Hook 中的示例')
        require(current.count('EXTENSION_START') == counts[-1] and full.count('EXTENSION_SKILL') <= 1,
                '会话扩展丢失或重复')
        require(current.count('FIRST_HOOK') == int(turn == 0), '压缩恢复了首轮的临时 Hook')
        if turn >= 2:
            require(current.count('STEP_HOOK_') == 1 and f'STEP_HOOK_{turn}' in current, '恢复时混入旧 Hook')
    require(positions[0] is None and positions[1] is not None and positions[1:] == [positions[1]] * 3,
            f'原厂检查点未形成预期的一次压缩 {positions}')
    require(counts == [1, 0, 1, 0], f'压缩越过后应只恢复一次会话扩展 {counts}')
    return {'checkpoint': positions[1], 'current_skill_counts': counts}


def verify_client_extensions(request, wait_idle, request_ids):
    """用真实 V2 入口和合成 TLS 接收端核对四档指令及跨轮上下文。
    @param request 网关入口。@param wait_idle 等待原生收口。@param request_ids 公开请求编号。
    @return 仅包含策略、计数及内核身份的验证摘要。
    """
    path, option = '/v1/messages', 'client_system_prompt_policy'
    action = 'native_with_extensions'
    mixed = ('SessionStart hook additional context: START_ONE\n# Environment\n'
             'The following skills are available:\n- exact-Skill: DESC_ONE\n'
             'UserPromptSubmit hook additional context: HOOK_ONE')
    tools = [{'name': 'Skill', 'description': 'USE_SKILL_TOOL',
              'input_schema': {'type': 'object', 'properties': {'skill': {'type': 'string'}}}}]
    messages = [
        {'role': 'user', 'content': [{'type': 'text', 'text': '<system-reminder>CLAUDE.md PROJECT_ONE</system-reminder>'},
                                     {'type': 'text', 'text': 'QUESTION_ONE'}]},
        {'role': 'system', 'content': [{'type': 'text', 'text': mixed}]},
    ]
    body = {'model': MODEL, 'max_tokens': 1024, 'messages': messages, 'tools': tools,
            'system': [{'type': 'text', 'text': 'TOP_CUSTOM'}, {'type': 'text', 'text': 'TOP_APPEND'}]}
    results = []

    def dispatch(route, payload, session, label):
        """提交一次并读取实际发送证据。@param route 接口。@param payload 请求。@param session 会话。
        @param label 用例名。@return 回包、原生正文及策略回执。
        """
        before = len(tui_main_generations())
        status, raw = request(route, payload, session_id=session)
        require(status == 200, f'{label} 请求失败 {status} {raw[:200]!r}')
        wait_idle()
        calls = tui_main_generations()[before:]
        require(len(calls) == 1, f'{label} 主模型提交次数异常 {len(calls)}')
        if payload.get('stream'):
            require(any(frame['type'] == 'message_stop' for frame in sse_frames(raw)), f'{label} 缺少流终态')
        if ':streamGenerateContent' in route:
            require(any('candidates' in frame for frame in sse_frames(raw)), f'{label} 缺少 Gemini 流响应')
        # V2 通过原厂终端投递，按已落库的处理回执取证。主模型调用次数来自 TLS 接收端。
        until = time.monotonic() + 10
        while True:
            status, detail = request('/admin/request-diagnostics/' + request_ids[-1], admin=True)
            attempts = json.loads(detail).get('attempts', []) if status == 200 else []
            if len(attempts) == 1:
                context = attempts[0]['context']
                if (context.get('system_prompt_policy') or {}).get('source'):
                    break
            require(time.monotonic() < until, f'{label} 缺少 V2 策略回执')
            time.sleep(.1)
        require(context.get('kernel') == 'agy_tui'
                and context.get('agy_adapter_revision') == os.environ['AGY_TEST_PRIMARY_KERNEL'],
                f'{label} 内核绑定错误')
        policy = context['system_prompt_policy']
        require('TOP_CUSTOM' not in json.dumps(policy) and 'START_ONE' not in json.dumps(policy),
                f'{label} 策略摘要含有正文')
        results.append({'case': label, 'source': policy.get('source'),
                        'present': policy.get('client_extensions_present'),
                        'checkpoint': policy.get('client_extension_checkpoint')})
        return raw, calls[0]['body']['request'], policy

    def native_sections(text):
        """对照原厂稳定系统段，排除会随工作区和时间变化的用户信息。@param text 系统段。@return 稳定段。"""
        sections = dict(re.findall(r'^<([a-z0-9_]+)>\n(.*?)^</\1>$', text, re.MULTILINE | re.DOTALL))
        sections.pop('user_information', None)
        require('guidelines' in sections and 'messaging' in sections and '<System Prompt>' not in text,
                '缺少 V2 原厂默认系统段')
        return re.sub(r'<user_information>.*?</user_information>', '', text, flags=re.DOTALL)

    reference, declarations = None, None
    for mode, source in [('independent', 'cortex_custom_system'), ('user_reminder', 'cortex_user_reminder'),
                         ('ignore', 'cortex_native_default'), (action, 'cortex_native_default')]:
        status, saved = request('/admin/accounts/1', {option: mode, 'agy_system_prompt_homoglyph_enabled': False}, admin=True)
        require(status == 200 and json.loads(saved)[option] == mode, '客户端系统词设置保存失败')
        session = str(uuid.uuid4())
        reply, wire, report = dispatch(path, body, session, mode)
        system = '\n'.join(part.get('text', '') for part in wire['systemInstruction']['parts'])
        user = tui_current_input(wire)
        if declarations is None:
            declarations = wire['tools']
        require(wire['tools'] == declarations, f'{mode} 改变原生工具目录')
        require(report.get('source') == source and report['client_extensions_configured'] == (mode == action),
                f'{mode} 设置与内核回执不符')
        require(user.count('PROJECT_ONE') == user.count('QUESTION_ONE') == 1, f'{mode} 用户块改变')
        for marker in ('TOP_CUSTOM', 'TOP_APPEND', 'exact-Skill', 'DESC_ONE', 'START_ONE', 'HOOK_ONE'):
            expected_user = mode == 'user_reminder' or mode == action and not marker.startswith('TOP_')
            require(system.count(marker) == int(mode == 'independent') and user.count(marker) == int(expected_user),
                    f'{mode} 的 {marker} 位置错误')
        if mode == 'ignore':
            reference = native_sections(system)
        if mode == action:
            require(reference == native_sections(system) and report['client_extensions_present'] is True
                    and report.get('client_extension_checkpoint') is True,
                    '保留扩展时的 AGY 原生系统段或提醒回执异常')
            require(all(line in user for line in mixed.splitlines()) and 'TOP_' not in json.dumps(wire),
                    '首轮混合块丢失或残留顶层指令')
            follow = {**body, 'stream': True, 'system': 'TOP_REPLACED', 'messages': [
                *messages, {'role': 'assistant', 'content': json.loads(reply)['content']},
                {'role': 'user', 'content': '/exact-Skill BODY_TWO'},
                {'role': 'system', 'content': 'UserPromptSubmit hook additional context: HOOK_TWO'}]}
            _, second, report = dispatch(path, follow, session, 'stream')
            tail = tui_current_input(second)
            require(tail.count('BODY_TWO') == tail.count('HOOK_TWO') == 1 and 'HOOK_ONE' not in tail
                    and 'TOP_' not in json.dumps(second), '流式追问的 Hook 归属异常')
            require(json.dumps(second['contents']).count('DESC_ONE') == 1, '热续轮技能列表遗漏或重复')
            count = len(tui_main_generations())
            status, retry = request(path, {**follow, 'system': 'TOP_RETRY'}, session_id=session)
            require(status == 200 and any(frame['type'] == 'message_stop' for frame in sse_frames(retry))
                    and len(tui_main_generations()) == count, '已省略的顶层变更导致流式追问重复提交')
            _, restored, _ = dispatch(path, {**follow, 'stream': False}, str(uuid.uuid4()), 'history_import')
            history = json.dumps(restored['contents'])
            require('TOP_' not in json.dumps(restored) and history.count('DESC_ONE') == 1
                    and history.count('HOOK_ONE') == history.count('HOOK_TWO') == 1,
                    '完整历史导入重复或遗漏扩展')
    status, _ = request('/admin/accounts/1', {'agy_system_prompt_homoglyph_enabled': True}, admin=True)
    require(status == 200, '开启同形体转换失败')
    _, wire, report = dispatch(path, {**body, 'system': ''}, str(uuid.uuid4()), 'empty_system')
    require(all(line in tui_current_input(wire) for line in mixed.splitlines())
            and report['enabled'] and report['replaced_codepoints'] == 0,
            '同形体转换改变扩展标识')
    # 复刻客户端混合文本与独立署名块。按客户端实际分组检查所有开关组合，包含旧账号的默认值。
    identity = ('You are powered by the model named Sonnet 5.5. The exact model ID is claude-sonnet-5-5. '
                'Assistant knowledge cutoff is June 2026.')
    budget = '<total_tokens>15000000 tokens left</total_tokens>'
    git = ("<system-reminder>\nAttribution for git commits and pull requests you create from here on "
           "(this replaces Claude Code's own earlier attribution guidance):\n"
           "- End git commit messages with:\nCo-Authored-By: AUTO_AUTHOR\n"
           "- End pull request descriptions with:\nAUTO_PR_NOTE\n</system-reminder>\n")
    generated = copy.deepcopy(body)
    generated['messages'][0]['content'].insert(1, {'type': 'text', 'text': git})
    generated['messages'][1]['content'][0]['text'] = mixed.replace(
        '# Environment\n', f'# Environment\n\n{identity}\n\n').replace(
        'The following skills are available:\n- exact-Skill: DESC_ONE\n',
        'The following skills are available for use with the Skill tool:\n'
        '- update-config: BUILTIN_CFG\n- keybindings-help: BUILTIN_KEY\n'
        '- claude-api: BUILTIN_API\n- exact-Skill: DESC_ONE\n').replace(
        'UserPromptSubmit', f'\n{budget}\n\nUserPromptSubmit')
    fields = ['agy_keep_model_identity', 'agy_keep_git_attribution', 'agy_keep_token_budget', 'agy_keep_builtin_claude_skills']
    for mask in range(16):
        choices = {name: bool(mask & (1 << i)) for i, name in enumerate(fields)}
        if mask:
            status, raw = request('/admin/accounts/1', choices, admin=True)
            require(status == 200 and all(json.loads(raw)[k] == value for k, value in choices.items()),
                    f'第 {mask} 组条目回读不符')
        _, wire, report = dispatch(path, generated, str(uuid.uuid4()), f'items_{mask}')
        user = tui_current_input(wire)
        require(report.get('client_extension_checkpoint') is True and 'TOP_' not in json.dumps(wire)
                and all(user.count(mark) == 1 for mark in ('exact-Skill', 'PROJECT_ONE', 'HOOK_ONE', 'START_ONE')),
                f'第 {mask} 组波及其他扩展')
        for mark, bit in [(identity, 1), ('AUTO_AUTHOR', 2), ('AUTO_PR_NOTE', 2), (budget, 4),
                          ('BUILTIN_CFG', 8), ('BUILTIN_KEY', 8), ('BUILTIN_API', 8)]:
            require(user.count(mark) == int(bool(mask & bit)), f'第 {mask} 组的第 {bit} 项不符')
    status, _ = request('/admin/accounts/1', dict.fromkeys(fields, False), admin=True)
    require(status == 200, '恢复四个条目的默认值失败')
    # 摘要后单独的自动提醒被关闭，后面的稳定清单仍属于原用户轮。
    summary = ('This session is being continued from a previous conversation that ran out of context. '
               'The summary below covers the earlier portion of the conversation.\n\nSummary:\n合成摘要')
    restored = {**body, 'messages':[
        {'role':'user','content':summary}, {'role':'assistant','content':'上轮结束'},
        {'role':'user','content':f'<system-reminder>{budget}</system-reminder>'},
        {'role':'system','content':'SessionStart hook additional context: ANCHOR_SKILL'},
        {'role':'assistant','content':'已准备'}, {'role':'user','content':'ANCHOR_QUESTION'}]}
    _, wire, policy = dispatch(path, restored, str(uuid.uuid4()), 'compact_reminder_only')
    sent = json.dumps(wire['contents'])
    require(policy.get('client_extension_checkpoint') is True and sent.count('ANCHOR_SKILL') == 1
            and 'ANCHOR_QUESTION' in tui_current_input(wire) and budget not in sent,
            '压缩后自动提醒改变了扩展位置或当前问题')
    gemini = {'systemInstruction': {'parts': [{'text': 'TOP_GEMINI'}]},
              'contents': [{'role': 'user', 'parts': [{'text': 'NATIVE_USER'}, {'text': git}, {'text': budget}]}]}
    for endpoint in ['generateContent', 'streamGenerateContent?alt=sse']:
        _, wire, report = dispatch(f'/v1beta/models/{MODEL}:{endpoint}', gemini, str(uuid.uuid4()), endpoint)
        require('TOP_GEMINI' not in json.dumps(wire) and 'NATIVE_USER' in tui_current_input(wire)
                and 'AUTO_AUTHOR' in tui_current_input(wire) and budget in tui_current_input(wire)
                and report['source'] == 'cortex_native_default' and report['client_extensions_present'] is False
                and 'client_extension_checkpoint' not in report, '原生 Gemini 的系统段或用户内容异常')
    return {'client_extensions': results, 'kernel_revision': os.environ['AGY_TEST_PRIMARY_KERNEL'],
            'extension_checkpoint': verify_extension_checkpoint(request, wait_idle)}


def verify_tui_invalid_plan(request, wait_idle):
    """用真实 CLI 验证本地作废、同轮纠正和同会话下一问。
    @param request 真实网关入口。@param wait_idle 等待原生收口。@return 实测的纠正轮数。
    """
    tool = {'name': 'Read', 'input_schema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}}
    for stream in (False, True):
        session = str(uuid.uuid4())
        messages = [{'role': 'user', 'content': 'AGY_LOCAL_INVALID_WRAPPER 只读检查'}]
        body = {'model': MODEL, 'max_tokens': 256, 'tools': [tool], 'messages': messages}
        before = len(tui_main_generations())
        status, raw = request('/v1/messages', {**body, 'stream': stream}, session_id=session)
        wait_idle()
        calls = tui_main_generations()[before:]
        require(status == 200 and len(calls) == 2, '原厂未能在原轮完成一次纠正')
        results = [part['functionResponse'] for row in calls[-1]['body']['request']['contents']
                   for part in row['parts'] if 'functionResponse' in part]
        require(len(results) == 1 and results[0]['id'] == 'call_' + 'e019' * 8
                and results[0]['name'] == 'mcp_flowercaller_call_mcp_tool'
                and results[0]['response'].get('error'), '缺少原调用的本地拒调凭据')
        if stream:
            frames = sse_frames(raw)
            require(sum(frame.get('type') == 'message_stop' for frame in frames) == 1
                    and all(frame.get('type') != 'error' and frame.get('content_block', {}).get('type') != 'tool_use'
                            for frame in frames), '作废调用已公开或纠正轮未正常结束')
            text = ''.join(frame.get('delta', {}).get('text', '') for frame in frames)
            terminal = next(frame for frame in frames if frame.get('delta', {}).get('stop_reason'))
            require(terminal['delta']['stop_reason'] == 'end_turn', '纠正轮的流式停止原因有误')
            usage = terminal['usage']
        else:
            value = json.loads(raw)
            require(value['stop_reason'] == 'end_turn' and all(item['type'] != 'tool_use' for item in value['content']),
                    '作废调用已公开或纠正轮未正常结束')
            text = ''.join(item.get('text', '') for item in value['content'])
            usage = value['usage']
        require(text == '本地TLS回复' and (usage['input_tokens'], usage['cache_read_input_tokens'],
                usage['output_tokens']) == (2, 4, 10), '纠正后正文或两个原生模型步的累计用量有误')
        messages.extend([{'role': 'assistant', 'content': text}, {'role': 'user', 'content': '继续检查'}])
        status, raw = request('/v1/messages', body, session_id=session)
        wait_idle()
        turns = tui_main_generations()[before:]
        require(status == 200 and len(turns) == 3
                and json.loads(raw)['stop_reason'] == 'end_turn', '原轮纠正后的下一问未完成或重复生成')
        # 仅有相同的公开会话号也可能发生分叉。沿实际原生轨迹核对拒调、纠正和下一问。
        labels = [turn['body']['request']['labels'] for turn in turns]
        require(all(labels[0][key] and len({row[key] for row in labels}) == 1
                    for key in ('cascade_id', 'trajectory_id')), '原轮纠正或下一问切换了原生轨迹')
    return {'invalid_plan_recovery': {'turns': 2, 'continued': True}}


def verify_tui_media_followup(request, wait_idle, database):
    """验证系统提醒变化时，带图追问在原窗口恢复且可重读。
    @param request 真实网关入口。@param wait_idle 等待原生收口。@param database 隔离账号库。
    @return 实际恢复的图片数与后续追问结果。
    """
    path, session = '/v1/messages', str(uuid.uuid4())
    # 网关按账号能力准入，原版按合成上游的模型目录决定是否把图片交给模型。
    with database:
        usage = json.loads(database.execute('SELECT usage_data FROM accounts WHERE id=1').fetchone()[0])
        usage['capabilities']['png_inputs'] = {MODEL: True}
        database.execute('UPDATE accounts SET usage_data=? WHERE id=1', (json.dumps(usage),))
    status, _ = request('/admin/accounts/1', {'client_system_prompt_policy': 'user_reminder'}, admin=True)
    require(status == 200, '合成账号保存提醒策略失败')
    seed = {'role': 'user', 'content': 'AGY_MEDIA_PREVIOUS_QUESTION'}
    body = {'model': MODEL, 'max_tokens': 1024, 'system': 'AGY_MEDIA_OLD_SYSTEM', 'messages': [seed],
            'tools': [{'name': 'web_search_anysearch', 'input_schema': {'type': 'object'}}]}
    status, raw = request(path, body, session_id=session)
    require(status == 200, f'图文验证首轮失败 {status}')
    wait_idle()
    history = [seed, {'role': 'assistant', 'content': json.loads(raw)['content']}]
    photos = [fixture_png((24, 53, 91)), fixture_png((211, 49, 136))]
    images = [{'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': data}}
              for data in photos]
    new_system = 'AGY_MEDIA_NEW_SYSTEM'
    follow = {**body, 'system': new_system, 'messages': [*history, {'role': 'user', 'content': [
        images[0], {'type': 'text', 'text': 'AGY_MEDIA_FOLLOWUP'}, images[1]]}]}
    before = len(tui_main_generations())
    status, raw = request(path, follow, session_id=session)
    require(status == 200, f'系统提醒变化后的图文追问失败 {status}')
    wait_idle()
    answers = json.loads(raw)['content']
    calls = tui_main_generations()[before:]
    require(len(calls) == 1, '图文追问产生的主调用次数不符')
    parts = [part for row in calls[0]['body']['request']['contents'] for part in row['parts']]
    texts = '\n'.join(part.get('text', '') for part in parts)
    require(seed['content'] in texts and 'AGY_MEDIA_FOLLOWUP' in texts and texts.count(new_system) == 1
            and body['system'] not in texts, '恢复时丢失前文或沿用旧系统提醒')
    require([part['inlineData']['data'] for part in parts if 'inlineData' in part] == photos,
            '恢复时图片字节或顺序变化')
    status, raw = request(path, {**follow, 'stream': True}, session_id=session)
    frames = sse_frames(raw)
    kinds = [frame['type'] for frame in frames]
    require(status == 200 and kinds and kinds[-1] == 'message_stop' and kinds.count('message_stop') == 1
            and 'error' not in kinds, '图文重读未正常结束')
    text = ''.join(frame.get('delta', {}).get('text', '') for frame in frames)
    require(text == ''.join(block.get('text', '') for block in answers) == '本地TLS回复'
            and len(tui_main_generations()) == before + 1, '图文流式重读重复派发或返回了不同答案')
    later = {**follow, 'messages': [*follow['messages'], {'role': 'assistant', 'content': answers},
                                    {'role': 'user', 'content': 'AGY_AFTER_MEDIA'}]}
    status, raw = request(path, later, session_id=session)
    wait_idle()
    require(status == 200 and '本地TLS回复'.encode() in raw and len(tui_main_generations()) == before + 2,
            '图文恢复后原会话无法继续追问')
    # 缩短旧消息可能使热会话拒绝历史，独立会话里保持顶层系统提示和工具不变。
    edited_session = str(uuid.uuid4())
    previous = [seed, {'role': 'assistant', 'content': '第一轮回复'},
                {'role': 'user', 'content': 'AGY_PRIOR_LONG_MESSAGE'}, {'role': 'assistant', 'content': '第二轮回复'},
                {'role': 'user', 'content': 'AGY_BEFORE_HISTORY_EDIT'}]
    status, raw = request(path, {**body, 'messages': previous}, session_id=edited_session)
    wait_idle()
    require(status == 200, '旧历史验证首问失败')
    previous[2] = {'role': 'user', 'content': 'AGY_EDIT'}
    previous.extend([{'role': 'assistant', 'content': json.loads(raw)['content']},
                     {'role': 'user', 'content': [images[0], {'type': 'text', 'text': 'AGY_AFTER_EDIT'}]}])
    before = len(tui_main_generations())
    status, raw = request(path, {**body, 'messages': previous}, session_id=edited_session)
    wait_idle()
    calls = tui_main_generations()[before:]
    require(status == 200 and '本地TLS回复'.encode() in raw and len(calls) == 1,
            '旧历史变化后的图文续问未正常恢复')
    current = calls[0]['body']['request']
    parts = [part for row in current['contents'] for part in row['parts']]
    text = '\n'.join(part.get('text', '') for part in parts)
    require('AGY_EDIT' in text and 'AGY_PRIOR_LONG_MESSAGE' not in text
            and 'AGY_AFTER_EDIT' in tui_current_input(current)
            and [part['inlineData']['data'] for part in parts if 'inlineData' in part] == photos[:1],
            '旧历史变化后恢复的文字或末轮图片有误')
    return {'media_followup': {'images': len(photos), 'replayed': True, 'continued': True, 'edited_history': True}}


def verify_same_window_text(request, database, body):
    """同时运行原轮和纯文本新轮，核对重发与可选搜索声明。
    @param request 网关入口。@param database 隔离库。@param body 当前模型和目录。@return 脱敏次数。
    """
    path, session, token = '/v1/messages', str(uuid.uuid4()), 'synthetic-pure-text'
    initial = {'role': 'user', 'content': '确认纯文本前文'}
    status, raw = request(path, {**body, 'messages': [initial]}, session_id=session, token=token)
    require(status == 200, f'双名额纯文本前文失败 {status} {raw[:220]!r}')
    confirmed = [initial, {'role': 'assistant', 'content': json.loads(raw)['content']}]
    old, new, queued = 'AGY_PARITY_RUNNING_OLD', 'AGY_PARITY_RUNNING_NEW', 'AGY_PARITY_WAITING'
    markers = {marker: (threading.Event(), threading.Event()) for marker in (old, new, queued)}
    Upstream.held_requests.update(markers)
    search_count = sum(':generateContent' in event['path'] for event in Upstream.requests)
    original = {**body, 'messages': [*confirmed, {'role': 'user', 'content': old}]}
    continued = {**body, 'messages': [*confirmed, {'role': 'user', 'content': new}],
                 'tools': [*body['tools'], {'name': 'web_search', 'type': 'web_search_20250305'}]}
    full = {**body, 'messages': [*confirmed, {'role': 'user', 'content': queued}]}
    replay_query = ("SELECT COUNT(*) FROM request_diagnostics "
                    "WHERE json_extract(summary_json,'$.context.replay_of_request_id') IS NOT NULL")
    before = database.execute(replay_query).fetchone()[0]
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = pool.submit(request, path, original, session_id=session, token=token)
        try:
            require(markers[old][0].wait(18), '原文本轮没有到达模型')
            follow = pool.submit(request, path, continued, session_id=session, token=token)
            require(markers[new][0].wait(18), '同窗口纯文本新轮没有到达模型')
            require(not pending.done(), '新轮依赖原轮先完成')
            repeated = pool.submit(request, path, continued, session_id=session, token=token)
            until = time.monotonic() + 5
            while time.monotonic() < until and not repeated.done():
                if database.execute(replay_query).fetchone()[0] > before:
                    break
                time.sleep(.03)
            require(database.execute(replay_query).fetchone()[0] > before, '新轮在途重发未绑定到相同回复')
            waiting = pool.submit(request, path, full, session_id=session, token=token)
            require(not markers[queued][0].wait(.5) and not waiting.done(), '满额的独立执行未等待普通名额')
            markers[new][1].set()
            first, second = (caller.result(timeout=20) for caller in (follow, repeated))
            require(first[0] == second[0] == 200 and json.loads(first[1])['content'] == json.loads(second[1])['content'],
                    f'纯文本新轮重读失败 {(first[0], second[0])} {second[1][:200]!r}')
            require(markers[queued][0].wait(18), '普通名额释放后新轮没有开始')
            markers[queued][1].set()
            require(waiting.result(timeout=20)[0] == 200, '释放容量后，新问题没有完整回复')
        finally:
            for marker, (_, release) in markers.items():
                release.set()
                Upstream.held_requests.pop(marker, None)
        require(pending.result(timeout=20)[0] == 200, '原文本轮没有保留自己的回复')
    new_calls = [item for item in tui_main_generations() if new in tui_current_input(item['body']['request'])]
    require(len(new_calls) == 1, f'同一文本分支的模型派发次数为 {len(new_calls)}')
    require(sum(':generateContent' in event['path'] for event in Upstream.requests) == search_count,
            '普通追问触发了额外搜索')
    mismatched = {**body, 'messages': [{'role': 'user', 'content': '客户端压缩后的新前文'}, confirmed[1],
                  {'role': 'user', 'content': '从完整前文继续'}]}
    before = len(tui_main_generations())
    status, response = request(path, mismatched, session_id=session, token=token)
    require(status == 200 and '本地TLS回复'.encode() in response and len(tui_main_generations()) == before + 1,
            f'原工作区历史失配后未单次分叉 {status}')
    require(request(path, mismatched, session_id=session, token=token)[0] == 200
            and len(tui_main_generations()) == before + 1, '分叉后的同文重读重复派发')

    shared = str(uuid.uuid4())
    for agent, text in ((None, '主窗口独立历史'), ('fixture-child', '子窗口独立历史')):
        first = {**body, 'messages': [{'role': 'user', 'content': text}]}
        status, raw = request(path, first, session_id=shared, token=token, agent_id=agent)
        require(status == 200, f'同公开会话的独立首轮失败 {status}')
        wire = json.dumps(tui_main_generations()[-1]['body']['request']['contents'], ensure_ascii=False)
        require(text in wire and (not agent or '主窗口独立历史' not in wire), '子轮复用了主工作区前文')
        next_body = {**first, 'messages': [*first['messages'], {'role': 'assistant', 'content': json.loads(raw)['content']},
                    {'role': 'user', 'content': '各自继续'}]}
        require(request(path, next_body, session_id=shared, token=token, agent_id=agent)[0] == 200,
                '主子会话未按原执行键续问')

    # 线上 4bd4afdb、dcb7b5b5、deb86b4a 的顺序：子代理先建会话，无计费标记的额度探测随后到达，
    # 主窗口发起工具轮，回填后断流，再在原会话补一句「继续」。全程不得出现会话冲突。
    metadata = {'user_id': json.dumps({'session_id': str(uuid.uuid4())})}
    billing = [{'type': 'text', 'text': 'x-anthropic-billing-header: cc_version=2.1.293.fixture;'}]
    statuses = []

    def claude_code(payload, agent=None):
        status, raw = request(path, {**payload, 'metadata': metadata}, token=token, agent_id=agent, claude_code=True)
        statuses.append(status)
        return status, raw

    child = {**body, 'system': billing, 'stream': True, 'messages': [{'role': 'user', 'content': '子代理先建会话'}]}
    require(claude_code(child, 'fixture-explorer')[0] == 200, '子代理首轮失败')
    probe = {'model': MODEL, 'max_tokens': 1, 'messages': [{'role': 'user', 'content': 'quota'}]}
    require(claude_code(probe)[0] == 200, '额度探测失败')
    main = {**body, 'system': billing, 'messages': [{'role': 'user', 'content': 'AGY_HISTORY_TOOL 主窗口工具'}]}
    status, raw = claude_code(main)
    require(status == 200, f'主窗口工具轮失败 {status} {raw[:220]!r}')
    answer = json.loads(raw)
    call, = [part for part in answer['content'] if part['type'] == 'tool_use']
    result = {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'],
                                           'content': 'AGY_HISTORY_HOT_FAILURE'}]}
    # Claude Code 回写历史时补全工具声明的默认参数。原 ID 与名称不变，回填须认领原工具轮。
    filled = [{**part, 'input': {**part['input'], 'replace_all': False}} if part['type'] == 'tool_use' else part
              for part in answer['content']]
    interrupted = {**main, 'stream': True, 'messages': [*main['messages'],
                   {'role': 'assistant', 'content': filled}, result]}
    orphaned = "SELECT COUNT(*) FROM agy_tool_receipts WHERE phase='orphaned'"
    prior = database.execute(orphaned).fetchone()[0]
    status, raw = claude_code(interrupted)
    require(status == 200 and b'event: error' in raw, f'主窗口工具续轮没有按夹具断流 {status} {raw[:220]!r}')
    until = time.monotonic() + 20
    while database.execute(orphaned).fetchone()[0] <= prior:
        require(time.monotonic() < until, '断流的工具续轮缺少收口回执')
        time.sleep(.05)
    resumed = {**main, 'messages': [*interrupted['messages'][:-1],
               {'role': 'user', 'content': [*result['content'], {'type': 'text', 'text': '继续'}]}]}
    status, raw = claude_code(resumed)
    require(status == 200 and '本地TLS回复'.encode() in raw, f'断流后原会话「继续」失败 {status} {raw[:220]!r}')
    deliveries = [json.loads(line) for line in Path('/state/history-tool-deliveries.jsonl').read_text().splitlines()]
    require(409 not in statuses and deliveries.count([call['id']]) == 1,
            f'线上顺序回放出现会话冲突或旧工具重复执行 {statuses}')
    return {'plain_text_submissions': len(new_calls), 'optional_search_calls': 0, 'capacity_wait': True,
            'text_history_mismatch_fork': True, 'isolated_agent_sessions': True, 'production_order_conflicts': 0}


def verify_portable_tool_history(request, wait_idle, database, session, body, old_tools, old_key, scope):
    """验证完整工具历史在原窗口接纳新声明和换号。
    @param request 网关入口。@param wait_idle 发送器空闲检查。@param database 隔离库。
    @param session 公开会话。@param body 历史原始请求。@param old_tools 已完成的工具组。
    @param old_key 原批次。@param scope 原作用域。@return 脱敏结果。
    """
    path = '/v1/messages'
    with database:
        database.execute("UPDATE agy_tool_receipts SET session_scope=? WHERE batch_key=?",
                         ('tui:' + scope.removeprefix('tui:parked:'), old_key))
    standalone = {**body, 'tools': [*body['tools'], {'name': 'NewTool', 'input_schema': {'type': 'object'}}],
                  'messages': [*body['messages'], *old_tools, {'role': 'user', 'content': '带新工具声明继续'}]}
    status, raw = request(path, standalone, session_id=session)
    require(status == 200 and '本地TLS回复'.encode() in raw, f'新增声明续轮失败 {status} {raw[:220]!r}')
    wait_idle()
    with database:
        database.execute("UPDATE api_tokens SET allowed_accounts='1,2' WHERE token='synthetic-key'")
    control = '/admin/accounts/1/work-control'
    require(request(control, {'api_accepting': False}, admin=True)[0] == 200, '原账号停接失败')
    try:
        for paused in (True, False):
            if not paused:
                require(request(control, {'api_accepting': True}, admin=True)[0] == 200, '原账号恢复接单失败')
                Binding.unavailable_accounts.add(1)
            current = {**(body if paused else standalone), 'messages': [*standalone['messages'][:-1],
                       {'role': 'user', 'content': '停接后继续' if paused else '发送器不可用后继续'}]}
            before = len(tui_main_generations())
            status, raw = request(path, current, session_id=session)
            require(status == 200 and '本地TLS回复'.encode() in raw, f'独立历史换号失败 {status} {raw[:220]!r}')
            wait_idle()
            require(len(tui_main_generations()) == before + 1 and tui_main_generations()[-1]['authorization'] == 'Bearer synthetic-at-2',
                    '独立历史换号没有在获准账号上恰好执行一次')
        new_tool = {**current, 'messages': [*current['messages'],
                    {'role': 'assistant', 'content': json.loads(raw)['content']},
                    {'role': 'user', 'content': 'AGY_HISTORY_TOOL 备用账号新工具'}]}
        status, raw = request(path, new_tool, session_id=session)
        require(status == 200, f'备用账号新工具触发失败 {status} {raw[:220]!r}')
        answer = json.loads(raw)
        call, = [chunk for chunk in answer['content'] if chunk['type'] == 'tool_use']
        require(call['name'] == 'Read' and tui_main_generations()[-1]['authorization'] == 'Bearer synthetic-at-2',
                '独立工作区的后续工具归属不符')
        completed = {**new_tool, 'messages': [*new_tool['messages'],
                     {'role': 'assistant', 'content': answer['content']},
                     {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'],
                                                   'content': '备用账号合成读取结果'}]}]}
        status, raw = request(path, completed, session_id=session)
        require(status == 200 and '本地TLS回复'.encode() in raw, f'备用账号工具回填失败 {status} {raw[:220]!r}')
        wait_idle()
        deliveries = [json.loads(line) for line in Path('/state/history-tool-deliveries.jsonl').read_text().splitlines()]
        require(deliveries.count([call['id']]) == 1, '备用账号的工具结果未准确送达一次')
        with database:
            database.execute("UPDATE api_tokens SET allowed_accounts='1' WHERE token='synthetic-key'")
        before = len(tui_main_generations())
        denied = {**standalone, 'messages': [*standalone['messages'][:-1],
                  {'role': 'user', 'content': '未获准备用账号'}]}
        require(request(path, denied, session_id=session)[0] == 503 and len(tui_main_generations()) == before,
                '未获准的账号不得承接历史')
    finally:
        Binding.unavailable_accounts.discard(1)
    require(database.execute('SELECT account_id,phase FROM agy_tool_receipts WHERE batch_key=?',
                             (old_key,)).fetchone() == (1, 'failed'), '换号关联到了旧工具执行')
    return {'added_declaration': True, 'approved_backup_submissions': 2,
            'backup_tool_delivery': True, 'unauthorized_submissions': 0}


def verify_hot_tool_failure_recovery(request, wait_idle, database, restart_gateway, body):
    """核对已交付旧工具、部分正文和退出证据的恢复顺序。
    @param request 网关入口。@param wait_idle 发送器活动清理。@param database 隔离账本。
    @param restart_gateway 重启网关并丢弃内存响应。@param body 模型和工具目录。@return 验证摘要。
    """
    path = '/v1/messages'
    for maintenance in (False, True):
        session = str(uuid.uuid4())
        first = {**body, 'messages': [{'role': 'user', 'content': 'AGY_HISTORY_TOOL 热续验证'}]}
        status, raw = request(path, first, session_id=session)
        require(status == 200, f'热续验证首轮失败 {status} {raw[:160]!r}')
        answer = json.loads(raw)
        call, = [part for part in answer['content'] if part['type'] == 'tool_use']
        marker = 'AGY_HISTORY_HOT_CUTOVER' if maintenance else 'AGY_HISTORY_HOT_FAILURE'
        follow = {**first, 'stream': True, 'messages': [*first['messages'], {'role': 'assistant', 'content': answer['content']},
                  {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'], 'content': marker}]}]}
        orphaned = "SELECT COUNT(*) FROM agy_tool_receipts WHERE phase='orphaned'"
        prior = database.execute(orphaned).fetchone()[0]
        recovered = "SELECT COUNT(*) FROM agy_tool_receipts WHERE phase='success' AND recovered=1"
        prior_recovered = database.execute(recovered).fetchone()[0]
        fragment = '热续轮合成片段'.encode()
        status, raw = request(path, follow, session_id=session, first_chunk=maintenance)
        require(status == 200 and fragment in raw, f'热续有效正文缺失 {status} {raw[:180]!r}')
        if maintenance:
            operation = str(uuid.uuid4())
            epoch = receipt_fixture_gate(operation)
            try:
                cutover = Request('http://127.0.0.1:5674/admin/runtime/system-update/cutover',
                    data=json.dumps({'operation_id': operation, 'epoch': epoch}).encode(),
                    headers={'x-v3-service-token': SECRET, 'x-api-key': 'synthetic-admin', 'content-type': 'application/json'})
                with urlopen(cutover, timeout=10) as response:
                    require(json.load(response)['accepted'], '隔离网关未接纳维护中断')
                wait_idle()
            finally:
                receipt_fixture_gate()
        else:
            require(b'event: error' in raw, '进程异常缺少公开流终态')
            wait_idle()
        until = time.monotonic() + 20
        while database.execute(orphaned).fetchone()[0] <= prior:
            require(time.monotonic() < until, '热续原作业退出后缺少可携带历史回执')
            time.sleep(.05)
        before = len(tui_main_generations())
        if maintenance:
            # 网关重启丢弃内存响应后，持久回执仍让同正文重试认领独立分支。
            restart_gateway()
        # 中断的片段不再重放。原作业收口后同正文重试立即认领独立分支，并发请求共享一次派发。
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(request, path, follow, session_id=session) for _ in range(2)]
            results = [job.result() for job in pending]
        require(all(status == 200 and '本地TLS回复'.encode() in raw and fragment not in raw for status, raw in results),
                f'热续历史恢复没有完整回复 {[(status, raw[:140]) for status, raw in results]}')
        require(len(tui_main_generations()) == before + 1, '同文恢复实际派发次数错误')
        wait_idle()
        until = time.monotonic() + 20
        while database.execute(recovered).fetchone()[0] <= prior_recovered:
            require(time.monotonic() < until, '历史恢复完成后缺少持久回执')
            time.sleep(.05)
        deliveries = [json.loads(line) for line in Path('/state/history-tool-deliveries.jsonl').read_text().splitlines()]
        require(deliveries.count([call['id']]) == 1, '历史恢复重复执行了已送达的旧工具结果')
        restart_gateway()
        status, _ = request(path, follow, session_id=session)
        require(status == 410 and len(tui_main_generations()) == before + 1,
                f'已恢复的回执在响应回收后重新派发 {status}')
    return {'hot_process_failure_recovered': True, 'hot_cutover_recovered': True, 'hot_immediate_fork': True}


def verify_tui_long_stream(request, wait_idle):
    """镜像与内核声明长流时，模型首帧后静默超过原 240 秒预算仍完整结束，静默期间收到保活帧。
    @param request 网关入口。@param wait_idle 原生收口。@return 验证摘要。
    """
    body = {'model': MODEL, 'max_tokens': 256, 'stream': True,
            'messages': [{'role': 'user', 'content': 'AGY_TUI_LONG_STREAM 长时间静默'}]}
    # 前面的场景沿原 240 秒预算；本场景按编排在镜像和内核都声明能力时下发的绑定开启长流。
    Binding.tui_stream = True
    try:
        started = time.monotonic()
        status, raw = request('/v1/messages', body, session_id=str(uuid.uuid4()))
        elapsed = time.monotonic() - started
    finally:
        Binding.tui_stream = False
    require(status == 200 and b'event: message_stop' in raw and b'event: error' not in raw and elapsed > 240,
            f'长流静默后未完整结束 {status} {round(elapsed)}s {raw[-240:]!r}')
    comments, pings = raw.count(b': flower2api keepalive'), raw.count(b'event: ping')
    # 客户端读超时为 155 秒，静默 250 秒仍能读完说明保活帧持续到达。
    require(comments >= 6 and pings >= 3, f'静默期间保活帧不足 comment={comments} ping={pings}')
    wait_idle()
    return {'long_stream_seconds': round(elapsed), 'keepalive_comments': comments, 'keepalive_pings': pings}


def verify_tool_history_timeout_recovery(request, wait_idle, database, restart_gateway):
    """验证已停放回填的真实超时和旧 400 后原窗口续轮。
    @param request 网关入口。@param wait_idle 原生收口。@param database 隔离库。
    @param restart_gateway 复用回执数据库重启网关。@return 验收结果。
    """
    path, sid = '/v1/messages', str(uuid.uuid4())
    result_text = 'AGY_HISTORY_FIRST_RESULT'

    def tool_result(raw, name, result):
        message = json.loads(raw)
        call, = [part for part in message['content'] if part['type'] == 'tool_use']
        require(message['stop_reason'] == 'tool_use' and call['name'] == name, '原生工具归属不符')
        return [{'role': 'assistant', 'content': message['content']},
                {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'], 'content': result}]}]

    def check_text(raw):
        require('本地TLS回复'.encode() in raw, '原生回复缺少合成正文')

    body = {'model': MODEL, 'max_tokens': 1024, 'messages': [
        {'role': 'user', 'content': 'AGY_HISTORY_TOOL 初始工具'}],
        'tools': [{'name': name, 'input_schema': {'type': 'object',
                   'properties': {field: {'type': 'string'}}, 'required': [field]}}
                  for name, field in [('Agent', 'prompt'), ('Read', 'file_path')]]}
    text_result = verify_same_window_text(request, database, body)
    wait_idle()
    # 同窗口场景已有自己的工具送达，本场景只核对其后的记录。
    delivery_log = Path('/state/history-tool-deliveries.jsonl')
    delivered_before = len(delivery_log.read_text().splitlines()) if delivery_log.exists() else 0
    status, raw = request(path, body, session_id=sid)
    require(status == 200, '初始工具请求失败。'+str(status)+' '+raw.decode()[:250])
    old_tools = tool_result(raw, 'Agent', result_text)
    wait_idle()
    primary = Path('/native/agy-tui-sessions') / os.environ['AGY_TEST_PRIMARY_KERNEL']
    checkpoint, = primary.glob('*/session.json')
    parked = json.loads(checkpoint.read_bytes())
    require('parked_tool' in parked, '原工具轮缺少停放证明')

    # 前面的同窗口场景可能留下其他令牌的失败回执，只核对冷回填新增的记录。
    failed_rows = "SELECT batch_key,attempt_id,session_scope FROM agy_tool_receipts WHERE phase IN ('orphaned','failed')"
    earlier = {row[0] for row in database.execute(failed_rows)}
    Upstream.history_timeout_release = threading.Event()
    try:
        cold = {**body, 'stream': True, 'messages': [*body['messages'], *old_tools]}
        status, raw = request(path, cold, session_id=sid)
        require(status == 503, '冷回填首输出未超时。'+str(status)+' '+raw.decode()[:240])
        wait_idle()
    finally:
        Upstream.history_timeout_release.set()
        Upstream.history_timeout_release = None
    stopped = json.loads(checkpoint.read_bytes())
    require(stopped['phase'] == 'empty' and stopped.get('stop_history_key'), '冷回填未交接已核对的历史')

    # 重现上一版已经留在生产库中的旧会话和普通作用域失败回执。
    until = time.monotonic() + 25
    while (old_receipt := next((row for row in database.execute(failed_rows) if row[0] not in earlier), None)) is None:
        require(time.monotonic() < until, '冷回填收口后仍缺少持久回执')
        time.sleep(.05)
    old_key, old_attempt, scope = old_receipt
    require(bool(old_attempt) and scope.startswith('tui:parked:'), '超时尝试未按工具作用域登记')
    original = {'phase': 'active', 'model': parked['model'], 'request_id': old_attempt,
                'workspace': parked['workspace'], 'prompt_sha256': stopped['stop_history_key']}
    checkpoint.write_text(json.dumps(original))
    with database:
        database.execute(
            "UPDATE agy_tool_receipts SET phase='failed',source_id='',source_closed=1,session_scope=? WHERE batch_key=?",
            (scope.removeprefix('tui:parked:'), old_key))
    restart_gateway()
    large_user = 'AGY_HISTORY_START\n' + '历史文字\n' * 16000 + 'AGY_HISTORY_START_END'
    large_model = 'AGY_HISTORY_MIDDLE\n' + '历史答复\n' * 14000
    continued = {**body, 'messages': [{'role': 'user', 'content': large_user},
                                     {'role': 'assistant', 'content': large_model},
                                     {'role': 'user', 'content': 'AGY_HISTORY_TAIL'}, *old_tools,
                                      {'role': 'user', 'content': '继续'}]}
    initial_calls = len(tui_main_generations())
    with ThreadPoolExecutor(max_workers=2) as pool:
        callers = [pool.submit(request, path, continued, session_id=sid) for _ in range(2)]
        left, right = (caller.result() for caller in callers)
    require(left[0] == right[0] == 200,
            '原窗口并发续轮失败。'+str((left[0], right[0]))+' '+right[1].decode()[:210])
    for key in ('content', 'usage', 'stop_reason'):
        require(json.loads(left[1])[key] == json.loads(right[1])[key], '并发重读改变了原回复')
    check_text(left[1])
    wait_idle()
    require(len(tui_main_generations()) == initial_calls + 1 and
            json.dumps(tui_main_generations()[-1]['body'], ensure_ascii=False).count(result_text) == 1,
            '历史续轮重复派发或丢失原工具结果')
    native = tui_main_generations()[-1]['body']['request']
    user_texts, model_texts = [], []
    for row in native['contents']:
        for part in row['parts']:
            require('functionCall' not in part, '历史函数调用进入了新会话的执行链')
            text = part.get('text', '')
            if row['role'] == 'model':
                model_texts.append(text)
            elif text.startswith('<USER_REQUEST>\n'):
                user_texts.append(text.removeprefix('<USER_REQUEST>\n').split('\n</USER_REQUEST>', 1)[0])
    require(''.join(user_texts[:2]) == large_user and large_model in model_texts and 'AGY_HISTORY_TAIL' in user_texts,
            '首个原生请求缺少早、中、晚历史')
    require('read_client_history' not in json.dumps(native), '历史仍依赖模型分页读取')
    require(json.loads(checkpoint.read_bytes()) == original, '原尝试的 active 检查点被独立执行覆盖')

    following = {**body, 'messages': [*continued['messages'],
        {'role': 'assistant', 'content': json.loads(left[1])['content']},
        {'role': 'user', 'content': 'AGY_HISTORY_TOOL 新工具'}]}
    status, raw = request(path, following, session_id=sid)
    require(status == 200, '原窗口的新工具请求失败。'+str(status)+' '+raw.decode()[:260])
    new_tools = tool_result(raw, 'Read', 'AGY_HISTORY_SECOND_RESULT')
    new_id = new_tools[-1]['content'][0]['tool_use_id']
    require(new_id != old_tools[-1]['content'][0]['tool_use_id'], '独立执行和原工具共用回填 ID')
    note = '查看最新代码后继续。'
    continued_tool = {**following, 'messages': [*following['messages'], *new_tools, {'role': 'user', 'content': note}]}
    before = len(Upstream.calls)
    status, raw = request(path, continued_tool, session_id=sid)
    require(status == 200, '独立工作区的新工具回填失败。'+str(status)+' '+raw.decode()[:260])
    check_text(raw)
    notes = [json.loads(line) for line in Path('/state/history-tool-followups.jsonl').read_text().splitlines()]
    require(len(Upstream.calls) == before and len(notes) == 1 and notes[0]['id'] == new_id and notes[0]['text'] == note,
            '追加文字未通过原工具轮交付')
    calls = len(Upstream.calls)
    replay_status, replay_raw = request(path, continued_tool, session_id=sid)
    require(replay_status == status == 200 and json.loads(replay_raw)['content'] == json.loads(raw)['content']
            and len(Upstream.calls) == calls, '新工具回填重读重复派发')
    last = {**body, 'messages': [*continued_tool['messages'],
        {'role': 'assistant', 'content': json.loads(raw)['content']},
        {'role': 'user', 'content': '恢复后再问一次'}]}
    status, raw = request(path, last, session_id=sid)
    require(status == 200, '原窗口后续文本请求失败。'+str(status)+' '+raw.decode()[:260])
    check_text(raw)
    wait_idle()
    require(database.execute('SELECT phase,attempt_id FROM agy_tool_receipts WHERE batch_key=?', (old_key,)).fetchone()
            == ('failed', old_attempt), '旧失败回执被独立执行覆盖')
    deliveries = [json.loads(line) for line in delivery_log.read_text().splitlines()[delivered_before:]]
    require(deliveries == [[new_id]], '应只向新工具送达一次结果')
    portable = verify_portable_tool_history(request, wait_idle, database, sid, body, old_tools, old_key, scope)
    hot = verify_hot_tool_failure_recovery(request, wait_idle, database, restart_gateway, body)
    return {'first_output_status': 503, 'same_session_reply': True, 'old_receipt_retained': True,
            'concurrent_submissions': 1, 'old_tool_replay': 0, 'new_tool_and_following_reply': True,
            'native_history_in_first_request': True, 'live_tool_text_followup': True,
            'cli': 'fixed_1.5.20', 'tool_boundary': 'fixture', **text_result, **portable, **hot}


EXECUTOR_RELAY_PROGRAM = r'''
import json, os, sys, tempfile, time
from pathlib import Path
from threading import Event
from agy_runtime import interactive, token_relay
from agy_runtime.contract import InputError

state = {}
relay = token_relay.TokenRelay('http://127.0.0.1:19090', lambda: state.get('snapshot'))
expires_at = int(time.time() * 1000) + 75000
snapshot = {'account_id': 1, 'credential_generation': 1, 'access_token': 'synthetic-at-1',
            'expires_at': expires_at, 'email': 'synthetic@example.test'}
state['snapshot'] = snapshot
image = os.open('/usr/local/bin/agy-1.5.20', os.O_RDONLY)
folder = Path(tempfile.mkdtemp(prefix='executor-relay-', dir='/state'))
actor = interactive.Conversation(image, folder, snapshot, 'http://127.0.0.1:19090', sys.argv[1], None, relay=relay)
result = {}
try:
    warm = actor.ask('AGY_EXECUTOR_RELAY_WARM 合成预热', time.monotonic() + 100, Event())
    result['warm_text'] = warm['text']
    # 热进程的访问令牌到期，网关没有送来新代次：本机端点只能拒绝刷新。
    state['snapshot'] = None
    time.sleep(max(0, expires_at / 1000 - time.time()) + 3)
    diagnostic = interactive.AttemptDiagnostics()
    started = time.monotonic()
    try:
        actor.ask('AGY_EXECUTOR_RELAY_REFUSED 合成刷新被拒', time.monotonic() + 150, Event(), diagnostic=diagnostic)
        result['error'] = None
    except InputError as error:
        result['error'] = str(error)
    result.update(elapsed=round(time.monotonic() - started, 1), facts=diagnostic.facts,
                  refused=relay.refused_at is not None and relay.refused_since(started),
                  error_card=actor.terminal.has_error_card,
                  rows=[row for row in actor.terminal.projection._visible_rows() if row][-10:])
finally:
    actor.close()
    relay.close()
print(json.dumps(result, ensure_ascii=False))
'''


def executor_log_shapes(*roots):
    """收集原厂执行器与重试日志的行形状，供核对分类规则。@param roots 原生 HOME 所在目录。
    @return 以日志路径和行号为键、去掉时间前缀的行。
    """
    shapes = {}
    for root in roots:
        for log in sorted(Path(root).glob('**/cli-*.log')):
            for index, line in enumerate(log.read_bytes().splitlines()):
                if (b'errorreport.go' in line or b'retrying in' in line or b'oauth2' in line) and b'ListExperiments' not in line \
                        and b'error getting token source' not in line:
                    shapes[(str(log), index)] = line.split(b'] ', 1)[-1][:200].decode('utf-8', 'replace')
    return shapes


def verify_executor_errors(request, wait_idle, request_ids, candidate):
    """真实原版 CLI 写下执行器错误后数秒内结束本轮，重试、慢模型和刷新被拒各沿原行为。
    @param request 网关入口。@param wait_idle 原生收口。@param request_ids 请求根列表。
    @param candidate 现役 V2 内核目录。@return 验证摘要。
    """
    def detail(request_id):
        """读取已收口的请求诊断。@param request_id 公开请求。@return 诊断详情。"""
        until = time.monotonic() + 15
        while True:
            status, raw = request('/admin/request-diagnostics/' + request_id, admin=True)
            if status == 200:
                value = json.loads(raw)
                if value['attempts'] and value['attempts'][-1].get('finished_at'):
                    return value
            require(time.monotonic() < until, '缺少执行器场景诊断')
            time.sleep(.2)

    def turn(marker, stream=False):
        """发起一次新轮并记录耗时与实际模型提交。@param marker 合成上游标记。@param stream 是否公开 SSE。@return 结果摘要。"""
        body = {'model': MODEL, 'max_tokens': 256, 'stream': stream,
                'messages': [{'role': 'user', 'content': marker + ' 合成执行器场景'}]}
        before = len(Upstream.calls)
        seen = executor_log_shapes('/native/agy-tui-sessions')
        started = time.monotonic()
        status, raw = request('/v1/messages', body, session_id=str(uuid.uuid4()))
        elapsed = round(time.monotonic() - started, 1)
        wait_idle()
        value = detail(request_ids[-1])
        diagnostic = value['attempts'][-1]['context'].get('agy_tui_diagnostic') or {}
        stopped = b'event: message_stop' in raw if stream else status == 200 and b'"stop_reason"' in raw
        return {'status': status, 'stopped': stopped, 'error_event': b'event: error' in raw,
                'elapsed': elapsed, 'calls': len(Upstream.calls) - before,
                # 原厂会另外提交 checkpoint，按请求类型单独核对用户轮。
                'main_calls': sum(call['body'].get('requestType') == 'custom_agent' for call in Upstream.calls[before:]),
                'error_stage': value['request'].get('error_stage'), 'error_code': diagnostic.get('error_code'),
                'provider_http_status': diagnostic.get('provider_http_status'),
                'body': raw[-300:].decode(errors='replace'),
                'lines': [line for key, line in executor_log_shapes('/native/agy-tui-sessions').items() if key not in seen]}

    Proxy.userinfo_failures = 1
    results = {'warm': turn('AGY_EXECUTOR_WARM')}
    require(results['warm']['status'] == 200 and results['warm']['stopped'], f'预热轮失败：{results["warm"]}')
    require(Proxy.userinfo_failures == 0 and results['warm']['main_calls'] == 1, '首次用户信息握手失败后应只提交一次用户轮')
    Proxy.userinfo_failures = None
    try:
        blocked = results['userinfo'] = turn('AGY_USERINFO_UNAVAILABLE')
        require(blocked['error_code'] == 'model_proxy_error' and not blocked['stopped']
                and blocked['calls'] == 0 and blocked['provider_http_status'] is None, f'资格检查网络错误分类失败：{blocked}')
    finally:
        Proxy.userinfo_failures = 0
    status, raw = request('/admin/accounts/1', admin=True)
    require(status == 200 and json.loads(raw)['status'] == 'active', '资格检查网络错误误停了账号')
    resumed = results['userinfo_recovered'] = turn('AGY_USERINFO_RECOVERED')
    require(resumed['stopped'] and resumed['main_calls'] == 1, f'连接恢复后原账号接单异常：{resumed}')
    # 线上镜像与内核均声明长流时，绑定按 1800 秒投影公开 SSE；首输出截止仍是 120 秒。
    Binding.tui_stream = True
    def executor_lines(result):
        return [line for line in result['lines'] if line.startswith('agent executor error: ')]

    for name, marker, code, stream in (
            ('unauthenticated', 'AGY_EXECUTOR_UNAUTHENTICATED', 'provider_authentication', False),
            ('unauthenticated_stream', 'AGY_EXECUTOR_UNAUTHENTICATED', 'provider_authentication', True)):
        result = results[name] = turn(marker, stream)
        # 原厂放弃本轮后不再等 120 秒首输出截止，诊断带上日志核验的上游状态。
        require((result['status'] != 200 or result['error_event']) and not result['stopped']
                and result['error_stage'] != 'first_output_timeout' and result['error_code'] == code
                and executor_lines(result) and result['elapsed'] < 15, f'{name} 没有快速失败：{result}')
    # 首次 503/429 时原厂只写重试行，并先在原生档案写出错误步骤；原档案路径照旧收口，实时日志检测不介入。
    for name, marker, code in (('unavailable', 'TLS_SYNTHETIC_UPSTREAM_UNAVAILABLE', 'cli_execution_error'),
                               ('quota_retrying', 'AGY_EXECUTOR_QUOTA_ONCE', 'provider_rate_limit')):
        result = results[name] = turn(marker, True)
        require(not executor_lines(result) and any('retrying in' in line for line in result['lines'])
                and result['error_code'] == code and result['elapsed'] < 15, f'{name} 的重试行为发生变化：{result}')
    result = results['slow'] = turn('AGY_EXECUTOR_SLOW', True)
    require(result['status'] == 200 and result['stopped'] and result['elapsed'] >= 20, f'慢模型被提前结束：{result}')
    environment = {**os.environ, 'PYTHONPATH': f'{candidate}:/opt/v3/python:/usr/local/bin'}
    completed = subprocess.run([sys.executable, '-B', '-c', EXECUTOR_RELAY_PROGRAM, MODEL], env=environment,
                               capture_output=True, timeout=400)
    require(completed.returncode == 0, '刷新被拒场景执行失败：' + completed.stderr.decode(errors='replace')[-2000:])
    relay = results['relay_refused'] = json.loads(completed.stdout.decode().strip().splitlines()[-1])
    require(relay['error'] == 'agy_tui_native_error' and relay['refused'] and relay['elapsed'] < 15
            and relay['facts'].get('error_code') == 'managed_credential_unavailable',
            f'本机刷新端点拒绝后没有快速失败：{relay}')
    results['log_shapes'] = sorted(set(executor_log_shapes('/native/agy-tui-sessions', '/state').values()))
    return results


def inside(homoglyph=False,capture_off=False,png=False,installed_adapter=False,kernel_selection=False,tool_deadlines=False,parallel_tools=False,
           *, shared_models=False, live_capacity=False, messages_search=False, continuation_modes=False,
           tool_receipts=False, system_reminder=False, reliability=False, candidate_runtime=False,
           system_reminder_rollback_source=None, text_timeout_recovery=False, tool_history_timeout_recovery=False,
           tui_search=False, auto_compact=False, terminal_text=False, client_extensions=False, executor_errors=False):
    """执行真实公共业务。@param homoglyph 检验系统策略。@param capture_off 验证关闭采集。@param png 核对图片与工具历史。@param installed_adapter 使用镜像内适配器。@param kernel_selection 验证内核切换。@param tool_deadlines 验证跨首轮期限的工具链。@param parallel_tools 验证同名工具。
    @param candidate_runtime 使用候选镜像内置发送器及同批控制网关。
    @param system_reminder_rollback_source 隔离挂载的旧 AGY Python 模块。
    @param text_timeout_recovery 核对普通文本超时。@param tool_history_timeout_recovery 核对工具历史超时。
    @param tui_search 核对 V2 独立搜索和原工具关联。@param auto_compact 核对账号自动压缩阈值。@return 脱敏验证摘要。
    """
    require(os.geteuid()==1001,'原生业务探针必须使用UID1001')
    os.umask(0o077)
    Upstream.png_support=png or terminal_text
    Upstream.messages_search=messages_search or tui_search
    Upstream.system_reminder=system_reminder
    native_v2_fixture = (text_timeout_recovery or tool_history_timeout_recovery or tui_search or auto_compact or terminal_text
                         or client_extensions or executor_errors)
    Upstream.native_v2_fixture = native_v2_fixture
    Upstream.client_extensions = client_extensions
    if messages_search:
        Upstream.model_mappings = {**Upstream.model_mappings, MESSAGES_LOW_MODEL: SHARED_MODELS['gemini-3.8-flash-low']}
    if shared_models:
        Upstream.model_mappings = SHARED_MODELS
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain('/state/server.crt','/state/server.key')
    proxy=ThreadingHTTPServer(('127.0.0.1',19090),Proxy)
    proxy.context=context;proxy.daemon_threads=True
    binding=ThreadingHTTPServer(('127.0.0.1',8765),Binding)
    for server in [proxy,binding]:
        threading.Thread(target=server.serve_forever,daemon=True).start()
    candidate = Path('/run/v3/agy-kernels') / os.environ['AGY_TEST_PRIMARY_KERNEL']
    registration = json.loads((candidate / 'kernel.json').read_bytes())
    config={'binding':{'account_id':1,'environment_id':ENVIRONMENT,'generation':1,'endpoint':'http://localhost:8091',
        'secret':SECRET,'release_id':'synthetic-release'},'proxy_url':'http://127.0.0.1:19090',
        'allowed_origin':'https://cloudcode-pa.googleapis.com','native_capture_dir':'/state/capture',
        'agy':{'protocol_version':registration['protocol_version'],'source_sha256':registration['source_sha256'],
            'module_root':str(candidate),'binary_path':'/usr/local/bin/agy-1.5.20','work_root':'/native/agy/kernels/'+candidate.name,
            'max_workers':3 if live_capacity else 1,
            'memory_mib':1536 if (png or live_capacity or tool_history_timeout_recovery or executor_errors
                                  or Path('/opt/claude-code').is_file()) else 768}}
    if native_v2_fixture:
        config['agy'].update(backend='agy_tui', adapter_revision=candidate.name)
        Binding.agy_request_backend = 'agy_tui'
        Binding.long_generation = True
    if capture_off:config.pop('native_capture_dir')
    Path('/state/sender.json').write_text(json.dumps(config))
    if tool_receipts or tool_history_timeout_recovery:
        receipt_fixture_gate()
        os.environ['V3_UPDATE_GATE_DIR']='/state/receipt-gate'
        os.environ['V3_ACCOUNT_RELEASE']=os.environ['V3_RELEASE']
    outputs=[];children=[]
    sender_path = '/usr/local/bin/account-sender' if candidate_runtime else '/opt/sender'
    processes = [(sender_path, 'sender')]
    if tool_history_timeout_recovery:
        revision = os.environ['AGY_TEST_ALTERNATE_KERNEL']
        alternate = {**config, 'binding': {**config['binding'], 'account_id': 2,
                     'environment_id': ALTERNATE_ENVIRONMENT},
                     'agy': {**config['agy'], 'max_workers': 2, 'work_root': '/native/agy/kernels/' + revision,
                             'module_root': '/run/v3/agy-kernels/' + revision,
                             'adapter_revision': revision}}
        Path('/state/sender-alternate.json').write_text(json.dumps(alternate))
        processes.append((sender_path, 'sender-alternate'))
        Binding.alternate = True
    processes.append(('/opt/gateway', 'gateway'))
    for executable,name in processes:
        output=open('/state/'+name+'.log','wb');outputs.append(output)
        command=[executable]
        if Path('/opt/verify-lib/ld-linux-x86-64.so.2').is_file():
            command=['/opt/verify-lib/ld-linux-x86-64.so.2','--library-path','/opt/verify-lib',executable]
        environment = os.environ.copy()
        if tool_history_timeout_recovery and name.startswith('sender'):
            address = '127.0.0.2' if name == 'sender-alternate' else '127.0.0.1'
            environment.update(V3_SENDER_LISTEN=address + ':8091',
                               V3_SENDER_CONFIG='/state/' + name + '.json')
        children.append(subprocess.Popen(command,stdout=output,stderr=subprocess.STDOUT,env=environment))
    request_ids=[]
    def request(path,body=None,admin=False,first_tool_frame=False,token='synthetic-key',*,session_id=None,first_chunk=False,
                agent_id=None,claude_code=False):
        """使用真实 HTTP 请求。@param path 路径。@param body 正文。@param admin 管理调用。@param first_tool_frame 首工具后退出。@param token 合成令牌。@param session_id 会话。@param first_chunk 首内容后退出。@param agent_id 子代理。@param claude_code 按官方 CLI 来源发送。@return 状态与正文。"""
        headers={'x-api-key':'synthetic-admin' if admin else token,'content-type':'application/json'}
        if not admin:headers['X-Synthetic-Ingress']='never-upstream'
        if session_id is not None:headers['X-Session-Id']=session_id
        if agent_id is not None:headers['x-claude-code-agent-id']=agent_id
        if (messages_search or continuation_modes or tool_receipts or system_reminder or native_v2_fixture) and path=='/v1/messages':
            headers['user-agent']='claude-cli/2.1.293 (external, cli)' if body.get('stream') else 'python-httpx/0.28.1'
        if claude_code:headers['user-agent']='claude-cli/2.1.293 (external, cli)'
        value=Request('http://127.0.0.1:5674'+path,data=json.dumps(body).encode() if body is not None else None,headers=headers,
            method='PUT' if body is not None and (path=='/admin/settings' or path.startswith('/admin/accounts/')) else None)
        try:
            with urlopen(value,timeout=255 if reliability else 155 if tool_history_timeout_recovery else 125) as response:
                if response.headers.get('x-cc2api-request-id'):request_ids.append(response.headers['x-cc2api-request-id'])
                if first_tool_frame or first_chunk:
                    received=[]
                    for line in response:
                        received.append(line)
                        if first_chunk and line.startswith(b'data: ') and json.loads(line[6:]).get('type')=='content_block_delta':
                            break
                        if line.startswith(b'data: ') and any('functionCall' in part
                            for candidate in json.loads(line[6:]).get('candidates',[])
                            for part in candidate.get('content',{}).get('parts',[])):
                            break
                    return response.status,b''.join(received)
                return response.status,response.read()
        except HTTPError as error:
            if error.headers.get('x-cc2api-request-id'):request_ids.append(error.headers['x-cc2api-request-id'])
            return error.code,error.read()
    def restart_gateway():
        """重启合成网关进程，保留同一个测试数据库。@return 无。"""
        children[-1].terminate()
        children[-1].wait(12)
        children[-1]=subprocess.Popen(command,stdout=outputs[-1],stderr=subprocess.STDOUT)
        until=time.monotonic()+25
        while time.monotonic()<until:
            require(children[-1].poll() is None,'重启后的隔离网关进程退出')
            try:
                if request('/api/hello')[0]==200:return
            except OSError:
                pass
            time.sleep(.05)
        raise ValueError('重启后隔离网关未就绪')
    def sender_status(timeout=5, account=1):
        """读取合成发送器状态。@param timeout 单次预算。@param account 测试账号。@return 私有状态。"""
        value=Request(f'http://127.0.0.{account}:8091/internal/status',headers={'authorization':'Bearer '+SECRET})
        with urlopen(value,timeout=timeout) as response:return json.load(response)
    def wait_idle():
        """等待原生退役及许可实际释放。@return 无。"""
        until=time.monotonic()+85
        while time.monotonic()<until:
            if sender_status()['active']==0 and (not Binding.alternate or sender_status(account=2)['active']==0):
                return
            time.sleep(.1)
        raise ValueError('固定原版活动许可未释放')
    try:
        until=time.monotonic()+30
        readiness = '首次连接'
        while time.monotonic()<until:
            require(all(child.poll() is None for child in children),'真实服务启动失败')
            try:
                status,_=request('/api/hello')
                sender=sender_status(2)
                readiness = f'网关 HTTP {status}，发送器代次 {sender.get("generation")}'
                if (status==200 and sender['environment_id']==ENVIRONMENT and sender['generation']==1
                        and (not Binding.alternate or sender_status(2, 2)['environment_id']==ALTERNATE_ENVIRONMENT)):
                    break
            except OSError as error:
                readiness = str(error)
                time.sleep(.1)
        else:
            raise ValueError('隔离网关与发送器未同时就绪。' + readiness)
        database=sqlite3.connect('/state/gateway.sqlite')
        with database:
            database.execute("INSERT INTO accounts(id,name,email,platform,token,device_id,auth_type,access_token,refresh_token,oauth_expires_at,concurrency,auto_telemetry,auto_poll_usage,usage_data) VALUES(1,'synthetic','synthetic@example.test','antigravity','','','oauth','synthetic-at-1','synthetic-rt','2099-01-01T00:00:00Z',1,0,0,?)",
                (json.dumps({'capabilities':{'model_mappings':Upstream.model_mappings}}),))
            database.execute("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES(1,1,'ready',1)")
            database.execute("INSERT INTO api_tokens(name,token,allowed_accounts,status) VALUES('synthetic','synthetic-key','1','active')")
            if parallel_tools or continuation_modes or tool_receipts:
                database.execute("INSERT INTO api_tokens(name,token,allowed_accounts,status) VALUES('other','synthetic-other','1','active')")
            if live_capacity:
                database.execute('UPDATE accounts SET concurrency=3 WHERE id=1')
            if Binding.alternate:
                database.execute("""INSERT INTO accounts(id,name,email,platform,token,device_id,auth_type,access_token,
                    refresh_token,oauth_expires_at,concurrency,auto_telemetry,auto_poll_usage,usage_data)
                    SELECT 2,'alternate','alternate@example.test',platform,token,device_id,auth_type,'synthetic-at-2',
                    refresh_token,oauth_expires_at,2,auto_telemetry,auto_poll_usage,usage_data FROM accounts WHERE id=1""")
                database.execute("INSERT INTO account_credential_states(account_id,generation,phase,updated_at_ms) VALUES(2,1,'ready',1)")
                database.execute("INSERT INTO api_tokens(name,token,allowed_accounts,status) VALUES('pure-text','synthetic-pure-text','2','active')")
        log_mode = 'info' if native_v2_fixture and capture_off else 'debug'
        require(request('/admin/settings',{'request_diagnostics_log_mode':log_mode},admin=True)[0]==200,'测试日志模式设置失败')
        base='/v1beta/models/'+MODEL+':'
        if tool_history_timeout_recovery:
            result = verify_tool_history_timeout_recovery(request, wait_idle, database, restart_gateway)
            database.close()
            if os.environ.get('AGY_TEST_LONG_STREAM') == '1':
                result.update(verify_tui_long_stream(request, wait_idle))
            return result
        if text_timeout_recovery:
            result = verify_text_timeout_recovery(request, wait_idle, request_ids, log_mode)
            database.close()
            return result
        if executor_errors:
            result = verify_executor_errors(request, wait_idle, request_ids, candidate)
            database.close()
            return result
        if system_reminder:
            def rollback():
                """等待原监督器收口，让同一 sender 加载挂载的旧适配。@return 无。"""
                wait_idle()
                require(sender_status()['agy']['module_root'] == config['agy']['module_root'], '候选适配未实际运行')
                config['agy']['module_root'] = str(system_reminder_rollback_source.parent)
                config['agy']['work_root'] = '/native/agy/kernels/' + system_reminder_rollback_source.parent.name
                replacement=Path('/state/sender.json.new')
                replacement.write_text(json.dumps(config))
                replacement.replace('/state/sender.json')
            result = verify_system_reminder(request, wait_idle, database, request_ids,
                rollback if system_reminder_rollback_source else None)
            if system_reminder_rollback_source:
                sender=sender_status()
                require(children[0].poll() is None and sender['generation']==1
                    and sender['agy']['module_root']==config['agy']['module_root'], '发送器未按原绑定加载旧适配')
                result['rollback'].update(module_root=sender['agy']['module_root'], sender_pid=children[0].pid)
            database.close()
            return result
        if tool_receipts:
            result=verify_tool_receipts(request,wait_idle,database,request_ids,restart_gateway)
            database.close()
            return result
        if reliability:
            result=verify_reliability(request,wait_idle,base)
            database.close()
            return result
        if continuation_modes:
            result=verify_continuation_modes(request,wait_idle,database,request_ids)
            database.close()
            return result
        if tui_search:
            result=verify_tui_search(request, wait_idle)
            database.close()
            return result
        if client_extensions:
            Binding.auto_compact_protocol = True
            result = verify_client_extensions(request, wait_idle, request_ids)
            database.close()
            return result
        if terminal_text:
            result = verify_terminal_text(request, wait_idle)
            result.update(verify_tui_invalid_plan(request, wait_idle))
            result.update(verify_tui_media_followup(request, wait_idle, database))
            database.close()
            return result
        if auto_compact:
            Binding.auto_compact_protocol = True
            result = verify_auto_compact(request, wait_idle, request_ids)
            result.update(verify_client_extension_tools(request, wait_idle))
            database.close()
            return result
        if messages_search:
            result=verify_messages_search(request,wait_idle,database)
            database.close()
            return result
        if live_capacity:
            database.close()
            return verify_live_capacity(request, wait_idle, base)
        if shared_models:
            result = verify_shared_models(request, request_ids, wait_idle)
            database.close()
            return result
        if parallel_tools:
            result=verify_parallel_tools(request,wait_idle,base)
            result['replay_model_calls']=verify_tool_result_retries(request,wait_idle,base,database,request_ids)
            database.close()
            return result
        if tool_deadlines:
            result=verify_tool_deadlines(request,wait_idle,base)
            database.close()
            return result
        if kernel_selection:
            result = verify_kernel_selection(request, wait_idle, base)
            database.close()
            return result
        if png:
            result=verify_png(request,request_ids,wait_idle,database,base)
            result['native_tls_and_runtime']=True
            result['claude_gateway_rejected_ingress']=verify_gateway_rejections(request)
            result['rejection_body_modes']=verify_rejection_body_modes(request,request_ids,base)
            result['native_safety_settings']=verify_native_safety(request,request_ids,wait_idle,base)
            result['full_egress_sources']=verify_egress_body_modes(request,request_ids,wait_idle,base)
            database.close()
            return result
        body={'contents':[{'role':'user','parts':[{'text':'TLS_SYNTHETIC_TEXT'}]}],
            'generationConfig':{'temperature':.2,'topP':.8,'maxOutputTokens':128}}
        if capture_off:
            with database:database.execute('UPDATE accounts SET agy_system_prompt_homoglyph_enabled=1 WHERE id=1')
            body['systemInstruction']={'parts':[{'text':'ABC system 中文'}]}
            require(request(base+'generateContent',body)[0]==200,'关闭采集的真实系统策略执行失败')
            wait_idle()
            require(len(Upstream.calls)==1,'关闭采集场景实际提交次数错误')
            wire=Upstream.calls[0]['body']['request']
            require(''.join(part.get('text','') for part in wire['systemInstruction']['parts'])=='ΑΒС ѕуѕtеm 中文','关闭采集时系统转换失效')
            request_id=request_ids[-1]
            until=time.monotonic()+10
            while True:
                status,raw=request(f'/admin/request-diagnostics/{request_id}',admin=True)
                if status==200 and (attempts:=json.loads(raw)['attempts']) and attempts[-1]['finished_at']:break
                require(time.monotonic()<until,'关闭采集时请求诊断尚未入账');time.sleep(.1)
            attempt=attempts[-1]
            require(attempt['runtime'] and attempt['runtime']['prepared_ms']>0,'关闭正文采集丢失本地准备耗时')
            status,raw=request(f'/admin/request-diagnostics/{request_id}/captures/{attempt["attempt_id"]}',admin=True)
            capture=json.loads(raw)
            require(status==200 and capture['state']=='disabled' and 'snapshot' not in capture,
                '关闭采集时快照接口未报告已关闭')
            for name in ['gemini-input.json','input-mapping.json','rpc.ndjson','native-stream.ndjson','protocol-output.ndjson']:
                require(not list(Path('/state').rglob(name)),'关闭采集仍保留请求正文归档：'+name)
            require(request('/admin/settings',{'request_diagnostics_rejected_body':'full'},admin=True)[0]==200,
                '完整正文设置保存失败')
            rejected={**body,'generationConfig':{'responseModalities':['IMAGE']}}
            require(request(base+'generateContent',rejected)[0]==400,'合成原生拒绝状态异常')
            request_id=request_ids[-1]
            until=time.monotonic()+10
            while True:
                status,raw=request(f'/admin/request-diagnostics/{request_id}',admin=True)
                detail=json.loads(raw)
                if status==200 and detail['request']['finished_at']:break
                require(time.monotonic()<until,'关闭采集的拒绝请求尚未入账');time.sleep(.1)
            require(detail['attempts'] and not detail['request'].get('native_rejection')
                and request(f'/admin/request-diagnostics/{request_id}/captures/{request_id}',admin=True)[0]==404,
                '完整正文绕过了账号内容采集开关')
            database.close()
            return {'passed':True,'evidence':'real_gateway_sender_native_tls_capture_off','network':'none',
                'real_model_submissions':0,'synthetic_native_model_submissions':1,'checks':['采集关闭仍实际转换','采集关闭保留本地准备耗时','收口后无请求正文归档','完整正文遵循账号内容采集开关']}
        status,raw=request(base+'generateContent',body)
        require(status==200,'固定原版非流式生成失败：'+str(status)+' '+raw.decode()[:500])
        result=json.loads(raw)
        require(result['usageMetadata']['totalTokenCount']==7 and result['candidates'][0]['content']['parts'][0]['text']=='本地TLS回复','原生响应或usage错误')
        status,raw=request(base+'streamGenerateContent?alt=sse',body)
        require(status==200 and raw.startswith(b'data: ') and b'[DONE]' not in raw,'固定原版SSE失败')
        tool=copy.deepcopy(body);tool['contents'][0]['parts'][0]['text']='TLS_SYNTHETIC_TOOL_SCHEMA'
        elements = [{'type': 'STRING'}, {'type': 'STRING'}, {'type': 'NUMBER'}, {'type': 'BOOLEAN'}]
        tool['tools'] = [{'functionDeclarations': [{'name': 'synthetic_tool', 'parameters': {
            'type': 'OBJECT', 'properties': {
                'x': {'type': 'INTEGER'}, 'action': {'const': 'query'},
                'where': {'type': 'ARRAY', 'items': {'type': 'ARRAY'}},
                'prefix': {'type': 'ARRAY', 'prefixItems': elements, 'items': False, 'maxItems': '3'},
                'legacy': {'type': 'ARRAY', 'items': elements, 'additionalItems': False},
            },
        }}]}]
        status,raw=request(base+'generateContent',tool)
        require(status==200,'固定原版工具首轮失败：'+str(status)+' '+raw.decode()[:500])
        result=json.loads(raw);content=result['candidates'][0]['content']
        calls = [part['functionCall'] for part in content['parts'] if 'functionCall' in part]
        require(len(calls) == 1 and calls[0]['args'] == SCHEMA_TOOL_ARGS
            and calls[0]['args']['where'][1][2] is True, '原生工具源帧缺失或筛选值类型改变')
        native_request = Upstream.calls[2]['body'].get('request', Upstream.calls[2]['body'])
        declarations = [declaration for group in native_request['tools']
            for declaration in group.get('functionDeclarations', []) if declaration.get('name') == 'synthetic_tool']
        require(len(declarations) == 1, '原生出站工具定义缺失或重复')
        properties = declarations[0]['parameters']['properties']
        require(isinstance(properties['where']['items'].get('items'), dict), '原生出站遗漏嵌套数组的 items')
        require(all(isinstance(properties[name].get('items'), dict) and str(properties[name].get('maxItems')) == maximum
            for name, maximum in (('prefix', '3'), ('legacy', '4'))), '原生出站遗漏新版或旧版元组的 items 或长度上限')
        require(properties['action'].get('enum') == ['query'], '原生出站遗失字符串常量约束')
        continuation=copy.deepcopy(tool)
        continuation['contents']+=[content,{'role':'user','parts':[{'functionResponse':{
            'id':'synthetic-call','name':'synthetic_tool','response':{'value':'TLS_SYNTHETIC_RESULT'}}}]}]
        with database:
            database.execute("UPDATE account_credential_states SET generation=2 WHERE account_id=1")
            database.execute("UPDATE accounts SET access_token='synthetic-at-2' WHERE id=1")
        status,raw=request(base+'generateContent',continuation)
        require(status==200,'固定原版工具新代续轮失败：'+str(status)+' '+raw.decode()[:500])
        require(request(base+'generateContent',continuation)==(status,raw),'重复工具回填未返回原响应')
        require(len(Upstream.calls)==4,'原生业务发生额外模型提交')
        require([call['authorization'] for call in Upstream.calls]==['Bearer synthetic-at-1']*3+['Bearer synthetic-at-2'],'原生AT代次错误')
        for call in Upstream.calls:
            generation=call['body'].get('request',call['body']).get('generationConfig',{})
            require('temperature' not in generation and 'topP' not in generation and generation.get('maxOutputTokens')==128,'实际出站参数策略错误')
        require(any('TLS_SYNTHETIC_RESULT' in json.dumps(call['body']) for call in Upstream.calls),'工具结果没有进入真实原生提交')
        repeat=copy.deepcopy(body);repeat['contents'][0]['parts'][0]['text']='TLS_SYNTHETIC_REPEAT'
        status,raw=request(base+'generateContent',repeat)
        require(status==200 and ''.join(part.get('text','') for part in json.loads(raw)['candidates'][0]['content']['parts'])=='本地TLS回复'*64,'原生重复源帧丢失或重复')
        for mode in ['TLS_SYNTHETIC_TRUNCATED','TLS_SYNTHETIC_CAPACITY']:
            failure=copy.deepcopy(body);failure['contents'][0]['parts'][0]['text']=mode
            expected=429 if mode=='TLS_SYNTHETIC_CAPACITY' else 503
            require(request(base+'generateContent',failure)[0]==expected,'原生错误或截断流被误分类：'+mode)
            wait_idle()
        invalid_schema = copy.deepcopy(body)
        invalid_schema['tools'] = [{'functionDeclarations': [{'name': 'synthetic_tool', 'parameters': {
            'type': 'OBJECT', 'properties': {'value': {'type': 'STRING', 'pattern': '('}},
        }}]}]
        before = len(Upstream.calls)
        status, raw = request(base + 'generateContent', invalid_schema)
        error = json.loads(raw)['error']
        require((status, error['code'], error['status']) == (500, 500, 'INTERNAL')
            and len(Upstream.calls) == before, '原版拒绝非法工具正则时未保留控制 HTTP 500')
        wait_idle()
        cancel=copy.deepcopy(body);cancel['contents'][0]['parts'][0]['text']='TLS_SYNTHETIC_CANCEL'
        value=Request('http://127.0.0.1:5674'+base+'streamGenerateContent?alt=sse',
            data=json.dumps(cancel).encode(),headers={'x-api-key':'synthetic-key','content-type':'application/json'})
        stream=urlopen(value,timeout=125)
        require(stream.readline().startswith(b'data: '),'原生取消场景缺少源首帧');stream.close()
        require(Upstream.cancelled.wait(15),'公共断连未关闭固定原版上游')
        # 私有active包含原生退役，确认真实收口后再观察后续请求。
        wait_idle()
        require(request(base+'generateContent',body)[0]==200,'原生取消后账号未恢复服务')
        require(len(Upstream.calls)==9,'错误或取消场景发生额外原生提交')
        wait_idle()
        value=Request('http://127.0.0.1:8091/internal/status',headers={'authorization':'Bearer '+SECRET})
        with urlopen(value,timeout=5) as response:state=json.load(response)
        require(state['agy']['image_decode_calls']==1 and state['agy']['workers']==1,'原生回归破坏共享映像或物理并发上限')
        policy_checks=homoglyph_cases(database,request,base,wait_idle) if homoglyph else []
        require(len(Upstream.calls)==(17 if homoglyph else 9),'原生策略回归入口数不符')
        until=time.monotonic()+10
        while True:
            status,raw=request('/admin/request-diagnostics?platform=antigravity&entry_protocol=gemini&page_size=200',admin=True)
            require(status==200,'真实原生诊断查询失败')
            records=json.loads(raw)
            if records['total']>=len(set(request_ids)):break
            require(time.monotonic()<until,'真实原生根记录没有持久化');time.sleep(.1)
        require(len(request_ids)==len(set(request_ids)),'HTTP根关联ID重复')
        require(records['total']==len(request_ids)+1,'目录、控制操作或后台任务混入HTTP根记录')
        require(all(row['context']['platform']=='antigravity' and row['context']['entry_protocol']=='gemini' for row in records['items']),'原生诊断平台或协议错误')
        require(records['health']['write_failures']==0 and records['health']['dropped_records']==0,'正常原生诊断存在写入缺口')
        attempts=[]
        for row in records['items']:
            status,raw=request('/admin/request-diagnostics/'+row['request_id'],admin=True)
            detail=json.loads(raw);attempts.extend(detail['attempts'])
            require(len(detail['attempts'])==row['attempt_count'],'实际尝试计数与详情不符')
        require(any(a['context']['tool_turn']['state']=='completed' for a in attempts if a['context'].get('tool_turn')),'原工具实际收口未记录')
        require(any(a['context']['tool_turn'].get('continuation_of_request_id') for a in attempts if a['context'].get('tool_turn')),'工具跨HTTP关联缺失')
        require(any(a['context']['usage']['usage_metadata'].get('cachedContentTokenCount')==2 for a in attempts if a['context'].get('usage')),'源缓存用量未记录')
        require(any(a['context'].get('control_state')=='completed' for a in attempts),'实际原生控制收口未记录')
        ingress=list(Path('/state/capture/api/agy-prepared/ingress/snapshots').glob('*.json'))
        require(bool(ingress),'实际HTTP入口独立旁路缺失')
        database.close()
        return {'policy_checks':policy_checks,'diagnostic_requests':records['total'],'diagnostic_attempts':len(attempts),'passed':True,'evidence':'real_gateway_sender_native_tls','network':'none','real_model_submissions':0,
            'synthetic_native_model_submissions':len(Upstream.calls),'credential_generations':[1,2],
            'cgroup_memory':state['agy']['cgroup_memory'],
            'checks':['公共Gemini非流式与SSE','原版TLS与证书校验','源响应及usage','实际出站参数','原生MCP结果回填',
                'concurrency=1新代续轮','重复回填复用原响应','64个重复源帧','截断及容量错误终态','控制 HTTP 500 原样交付','公共断连取消原生上游','真实收口及账号许可释放']}
    finally:
        for child in children:
            child.terminate()
        for child in children:
            try:child.wait(timeout=10)
            except subprocess.TimeoutExpired:child.kill();child.wait()
        for output in outputs:output.close()
        for server in [proxy,binding]:server.shutdown();server.server_close()


def candidate_gateway(client, account_ref, control_ref, output):
    """从同批候选取出网关，在账号容器中保留内置 sender 和 Python 运行时。
    @param client 本机 Docker 客户端。@param account_ref 候选账号镜像。
    @param control_ref 同批候选控制镜像。@param output 临时网关二进制路径。
    @return 两个本机镜像 ID。
    """
    images = {}
    labels = {}
    for role, reference in (('account', account_ref), ('control', control_ref)):
        image = client.images.get(reference)
        images[role] = image.id
        labels[role] = image.attrs['Config'].get('Labels') or {}
        require(labels[role].get('vibebench.role') == role, '候选镜像角色不匹配')
    for key in ('vibebench.release', 'vibebench.parent-revision', 'vibebench.gateway-revision'):
        require(labels['account'].get(key) and labels['account'][key] == labels['control'].get(key),
                '候选控制和账号镜像必须来自同一批源码')
    control = client.containers.create(images['control'])
    try:
        subprocess.run(['docker', 'cp', f'{control.id}:/app/claude-code-gateway', str(output)], check=True)
    finally:
        control.remove()
    return images


def prepare_probe_kernels(root, folder, args, volumes, client, installed_adapter):
    """准备现役内核与隔离夹具。@param root 源码根。@param folder 测试状态目录。
    @param args 已选回环。@param volumes 容器挂载。@param client 本机 Docker。
    @param installed_adapter 是否从实际镜像读取登记包。@return 容器环境及回退目录。
    """
    from types import SimpleNamespace

    from agy_artifact import prepare_registration
    from agy_kernel import KERNEL_FOLDER, _read_registration, stage
    from agy_kernel_release import REGISTRATION_ARCHIVE, REGISTRATION_KERNELS

    registration = folder / 'registration'
    if installed_adapter:
        registration.mkdir()
        archive = registration / REGISTRATION_ARCHIVE
        archive.write_bytes(_read_registration(SimpleNamespace(client=client), client.images.get(args.image)))
    else:
        archive = prepare_registration(root, registration)
    with tarfile.open(archive, 'r:gz') as packed:
        packed.extractall(registration, filter='data')
    v2 = (args.text_timeout_recovery or args.tool_history_timeout_recovery or args.tui_search or args.auto_compact
          or args.terminal_text or args.client_extensions or args.executor_errors)
    candidate = registration / REGISTRATION_KERNELS[int(v2)]
    fixtures = folder / 'fixtures'
    fixtures.mkdir()
    environment = {}

    def mount_kernel(path):
        """挂载与登记摘要相同的路径。@param path 内核目录。@return 容器路径。"""
        target = '/run/v3/agy-kernels/' + path.name
        volumes[str(path)] = {'bind': target, 'mode': 'ro'}
        return target

    if args.tool_history_timeout_recovery or args.tui_search or args.auto_compact:
        # 合成目录只下发内置工具。夹具连接调用方工具边界，其余沿真实 CLI。
        source = fixtures / 'agy_runtime'
        shutil.copytree(candidate / 'agy_runtime', source)
        target = source / 'tui_supervisor.py'
        entry = "if __name__ == '__main__':"
        module = target.read_text()
        require(module.count(entry) == 1, '原生监督器入口已变化')
        test_code = Path(__file__).with_name('fixtures').joinpath('agy_tui_history.py').read_text()
        target.chmod(0o600)
        target.write_text(module.replace(entry,
            test_code + '\ninteractive.Conversation = install(interactive.Conversation)\n\n' + entry))
        candidate = fixtures / KERNEL_FOLDER / stage(source, fixtures)
        if args.tool_history_timeout_recovery:
            # 两个真实发送器各自拥有按候选摘要绑定的工作根。
            target.write_text(target.read_text() + '\n# 备用账号的隔离夹具。\n')
            alternate = fixtures / KERNEL_FOLDER / stage(source, fixtures)
            mount_kernel(alternate)
            environment['AGY_TEST_ALTERNATE_KERNEL'] = alternate.name
    elif args.tool_receipts:
        require(not v2, '原生 V1 回执夹具需要原生内核')
        source = fixtures / 'agy_runtime'
        shutil.copytree(candidate / 'agy_runtime', source)
        shutil.copy2(Path(__file__).with_name('fixtures')/'agy_tool_receipt.py', source/'tool_receipt_fixture.py')
        kernel = source / 'kernel.py'
        entry = "if __name__=='__main__':raise SystemExit(main())"
        module = kernel.read_text()
        require(module.count(entry) == 1, '隔离内核入口已变化')
        kernel.chmod(0o600)
        kernel.write_text(module.replace(entry, 'from .tool_receipt_fixture import install\ninstall(Kernel, Bridge, RPC)\n' + entry))
        candidate = fixtures / KERNEL_FOLDER / stage(source, fixtures)
    elif args.kernel_selection:
        source = fixtures / 'agy_runtime'
        shutil.copytree(candidate / 'agy_runtime', source)
        mapping = source / 'gemini_contract.py'
        mapping.chmod(0o600)
        with mapping.open('a') as output:
            output.write('''
_base_history = native_history
def native_history(*args, **kwargs):
    steps = _base_history(*args, **kwargs)
    steps[-1]['userInput']['userResponse'] += ' TLS_SYNTHETIC_CANDIDATE'
    return steps
''')
        variant = fixtures / KERNEL_FOLDER / stage(source, fixtures)
        mount_kernel(variant)
        environment['AGY_TEST_SWITCH_KERNEL'] = variant.name
    mount_kernel(candidate)
    environment['AGY_TEST_PRIMARY_KERNEL'] = candidate.name
    labels = client.images.get(args.image).attrs['Config'].get('Labels') or {} if args.image else {}
    if labels.get('vibebench.agy-tui-stream-seconds') == '1800':
        # 镜像声明 V2 长流时追加跨过原 240 秒预算的静默场景。
        environment['AGY_TEST_LONG_STREAM'] = '1'
    native = folder / 'native'
    native.mkdir(mode=0o700)
    os.chown(native, 1001, 1001)
    volumes[str(native)] = {'bind': '/native', 'mode': 'rw'}
    rollback = None
    if args.system_reminder_rollback_source:
        path = fixtures / KERNEL_FOLDER / stage(args.system_reminder_rollback_source.resolve(strict=True), fixtures)
        rollback = mount_kernel(path) + '/agy_runtime'
    return environment, rollback


def main():
    """创建一次性CA并启动明确镜像，正式运行配置保持正常信任规则。@return 无。"""
    parser=argparse.ArgumentParser()
    parser.add_argument('--image')
    parser.add_argument('--control-image', help='使用同批候选的控制网关与账号内置发送器')
    parser.add_argument('--loader-root',type=Path)
    parser.add_argument('--inside',action='store_true')
    parser.add_argument('--homoglyph',action='store_true')
    parser.add_argument('--capture-off',action='store_true')
    parser.add_argument('--png',action='store_true')
    parser.add_argument('--installed-adapter',action='store_true')
    parser.add_argument('--kernel-selection',action='store_true')
    parser.add_argument('--tool-deadlines',action='store_true')
    parser.add_argument('--parallel-tools',action='store_true')
    parser.add_argument('--shared-models', action='store_true')
    parser.add_argument('--live-capacity', action='store_true')
    parser.add_argument('--messages-search', action='store_true')
    parser.add_argument('--continuation-modes', action='store_true')
    parser.add_argument('--tool-receipts', action='store_true')
    parser.add_argument('--reliability', action='store_true')
    parser.add_argument('--system-reminder', action='store_true')
    parser.add_argument('--system-reminder-rollback-source', type=Path)
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument('--text-timeout-recovery', action='store_true')
    recovery.add_argument('--tool-history-timeout-recovery', action='store_true')
    recovery.add_argument('--tui-search', action='store_true')
    recovery.add_argument('--auto-compact', action='store_true')
    recovery.add_argument('--terminal-text', action='store_true')
    recovery.add_argument('--client-extensions', action='store_true')
    recovery.add_argument('--executor-errors', action='store_true')
    parser.add_argument('--claude-code', type=Path)
    args=parser.parse_args()
    installed_adapter=args.installed_adapter or args.png or args.kernel_selection
    if args.system_reminder_rollback_source:
        require(args.system_reminder and not installed_adapter, '旧适配回退需要隔离源码适配和系统提示词场景')
    if args.control_image:
        require(args.installed_adapter and not args.loader_root, '候选整包验证需要镜像适配器和系统加载器')
    if args.inside:
        result = inside(args.homoglyph,args.capture_off,args.png,installed_adapter,args.kernel_selection,args.tool_deadlines,args.parallel_tools,
            shared_models=args.shared_models,live_capacity=args.live_capacity,messages_search=args.messages_search,
            continuation_modes=args.continuation_modes,tool_receipts=args.tool_receipts,
            system_reminder=args.system_reminder,reliability=args.reliability,candidate_runtime=bool(args.control_image),
            system_reminder_rollback_source=args.system_reminder_rollback_source,
            text_timeout_recovery=args.text_timeout_recovery,
            tool_history_timeout_recovery=args.tool_history_timeout_recovery,tui_search=args.tui_search,
            auto_compact=args.auto_compact, terminal_text=args.terminal_text, client_extensions=args.client_extensions,
            executor_errors=args.executor_errors)
        print(json.dumps(result, ensure_ascii=False))
        return
    require(bool(args.image),'需要明确的固定原版测试镜像')
    import docker
    root=Path(__file__).resolve().parents[2]
    package=source_path(root,'orchestrator')
    folder=Path(tempfile.mkdtemp(prefix='agy-native-tls-'))
    client=docker.from_env(timeout=60);container=None
    candidate_assets = None
    candidate_images = None
    try:
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=AGY local verification',
            '-addext','subjectAltName=DNS:*.googleapis.com','-keyout',str(folder/'server.key'),'-out',str(folder/'server.crt')],
            check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        trust=Path('/etc/ssl/certs/ca-certificates.crt').read_bytes()+(folder/'server.crt').read_bytes()
        (folder/'trust.pem').write_bytes(trust)
        # 只向一次性断网容器挂载信任根；正式适配无测试CA字段或跳过证书验证入口。
        folder.chmod(0o700);os.chown(folder,1001,1001)
        for path in folder.iterdir():
            path.chmod(0o600);os.chown(path,1001,1001)
        (folder/'capture').mkdir(mode=0o700);os.chown(folder/'capture',1001,1001)
        if args.png:
            # 复现升级写入共享采集区的 root 标记。新发送器须照常冷启动并保留采集。
            captures=folder/'capture/api/agy-prepared'
            for path in (captures.parent,captures,captures/'snapshots',captures/'ingress'):
                path.mkdir(mode=0o700);os.chown(path,1001,1001)
            for name in ('snapshots','ingress'):
                marker=captures/name/'retired.json'
                marker.write_text(json.dumps({'retired_at':time.time()-8*86400}))
                marker.chmod(0o600)
        host_prefix='flower2api-'+hashlib.sha256(b'synthetic').hexdigest()[:12]+'-'
        extra_hosts={host_prefix+ENVIRONMENT:'127.0.0.1'}
        if args.tool_history_timeout_recovery:
            extra_hosts[host_prefix+ALTERNATE_ENVIRONMENT] = '127.0.0.2'
        volumes={str(root/'services/gateway/target/debug/claude-code-gateway'):{'bind':'/opt/gateway','mode':'ro'},
            str(root/'services/gateway/target/debug/account-sender'):{'bind':'/opt/sender','mode':'ro'},
            str(Path(__file__).resolve()):{'bind':'/opt/probe.py','mode':'ro'},
            str(Path(__file__).with_name('source_layout.py')):{'bind':'/opt/source_layout.py','mode':'ro'},
            str(package/'agy_runtime'):{'bind':'/opt/orchestrator/agy_runtime','mode':'ro'},
            str(package/'runtime_files.py'):{'bind':'/usr/local/bin/runtime_files.py','mode':'ro'},
            str(folder):{'bind':'/state','mode':'rw'},
            str(folder/'capture'):{'bind':'/flows','mode':'rw'},
            str(folder/'trust.pem'):{'bind':'/etc/ssl/certs/ca-certificates.crt','mode':'ro'}}
        fixture_environment, rollback_module = prepare_probe_kernels(root, folder, args, volumes, client, installed_adapter)
        if installed_adapter:
            del volumes[str(package/'agy_runtime')]
        if args.control_image:
            candidate_assets = tempfile.TemporaryDirectory(prefix='agy-candidate-gateway-')
            gateway = Path(candidate_assets.name) / 'claude-code-gateway'
            candidate_images = candidate_gateway(client, args.image, args.control_image, gateway)
            del volumes[str(root/'services/gateway/target/debug/claude-code-gateway')]
            del volumes[str(root/'services/gateway/target/debug/account-sender')]
            del volumes[str(package/'runtime_files.py')]
            volumes[str(gateway)] = {'bind': '/opt/gateway', 'mode': 'ro'}
        if args.claude_code:
            require(args.messages_search,'Claude Code 验证需要 Messages 搜索场景')
            volumes[str(args.claude_code.resolve(strict=True))]={'bind':'/opt/claude-code','mode':'ro'}
        python_package='/opt/v3/python' if installed_adapter else '/opt/orchestrator'
        if args.loader_root:
            # 开发机调试产物可能依赖较新glibc，加载器只作用于测试Rust进程。
            for name in ['ld-linux-x86-64.so.2','libc.so.6','libm.so.6','libgcc_s.so.1']:
                library=(args.loader_root/name).resolve(strict=True)
                volumes[str(library)]={'bind':'/opt/verify-lib/'+name,'mode':'ro'}
        probe=['/opt/probe.py','--inside']
        if rollback_module:
            probe += ['--system-reminder-rollback-source', rollback_module]
        if args.control_image:
            probe += ['--control-image', args.control_image]
        for flag,enabled in (('--homoglyph',args.homoglyph),('--capture-off',args.capture_off),('--png',args.png),
                ('--installed-adapter',installed_adapter),('--kernel-selection',args.kernel_selection),('--parallel-tools',args.parallel_tools),
                ('--tool-deadlines',args.tool_deadlines),('--shared-models',args.shared_models),
                ('--live-capacity',args.live_capacity),('--messages-search',args.messages_search),
                ('--continuation-modes',args.continuation_modes),('--tool-receipts',args.tool_receipts),
                ('--system-reminder', args.system_reminder),('--reliability',args.reliability),
                ('--text-timeout-recovery', args.text_timeout_recovery),
                ('--tool-history-timeout-recovery', args.tool_history_timeout_recovery),('--tui-search',args.tui_search),
                ('--auto-compact', args.auto_compact),('--terminal-text', args.terminal_text),
                ('--client-extensions', args.client_extensions),
                ('--executor-errors', args.executor_errors)):
            if enabled:probe.append(flag)
        account_image = candidate_images['account'] if candidate_images else args.image
        container=client.containers.run(account_image,probe,entrypoint=['python3'],detach=True,
            user='1001:1001',network_mode='none',read_only=True,cap_drop=['ALL'],security_opt=['no-new-privileges:true'],
            mem_limit='1536m' if (args.png or args.live_capacity or args.claude_code or args.tool_history_timeout_recovery
                                  or args.executor_errors) else '768m',
            pids_limit=512,extra_hosts=extra_hosts,tmpfs={'/tmp':'rw,nosuid,nodev,size=128m'},
            volumes=volumes,environment={'PYTHONPATH':python_package+':/usr/local/bin','DATABASE_DRIVER':'sqlite',
                'DATABASE_DSN':'/state/gateway.sqlite','ADMIN_PASSWORD':'synthetic-admin','V3_SENDER_CONFIG':'/state/sender.json',
                'V3_RUNTIME_URL':'http://127.0.0.1:8765','V3_INTERNAL_TOKEN':SECRET,'V3_DEPLOYMENT_ID':'synthetic',
                'V3_RELEASE':'synthetic-release','LOG_LEVEL':os.environ.get('AGY_TEST_LOG_LEVEL','warn'),'TOKIO_WORKER_THREADS':'2', **fixture_environment},
            labels={'vibebench.test-task':'agy-request-records'})
        result=container.wait(timeout=540)
        logs=container.logs().decode(errors='replace')
        evidence=root/('.trellis/.runtime/agy-continuation-modes-private' if args.continuation_modes else '.trellis/.runtime/agy-messages-search-private' if args.messages_search else '.trellis/.runtime/agy-live-capacity-private' if args.live_capacity else '.trellis/.runtime/agy-shared-models-private' if args.shared_models else '.trellis/.runtime/agy-parallel-tools-private' if args.parallel_tools else '.trellis/.runtime/agy-tool-deadlines-private' if args.tool_deadlines else '.trellis/.runtime/agy-kernel-selection-private' if args.kernel_selection else '.trellis/.runtime/agy-png-loopback-private' if args.png else '.trellis/.runtime/agy-homoglyph-capture-off-private' if args.capture_off else '.trellis/.runtime/agy-homoglyph-loopback-private' if args.homoglyph else '.trellis/.runtime/agy-runtime-loopback-private')
        if args.tool_receipts:evidence=root/'.trellis/.runtime/agy-tool-receipts-private'
        if args.reliability:evidence=root/'.trellis/.runtime/agy-tool-reliability-private'
        if args.system_reminder:evidence=root/'.trellis/.runtime/agy-system-reminder-private'
        if args.text_timeout_recovery:evidence=root/'.trellis/.runtime/agy-text-timeout-recovery-private'
        if args.tool_history_timeout_recovery:evidence=root/'.trellis/.runtime/agy-tool-history-timeout-recovery-private'
        if args.tui_search:evidence=root/'.trellis/.runtime/agy-tui-search-private'
        if args.auto_compact:evidence=root/'.trellis/.runtime/agy-auto-compact-private'
        if args.terminal_text:evidence=root/'.trellis/.runtime/agy-terminal-text-private'
        if args.client_extensions:evidence=root/'.trellis/.runtime/agy-client-extensions-private'
        if args.executor_errors:evidence=root/'.trellis/.runtime/agy-executor-errors-private'
        if candidate_images:
            evidence = evidence.with_name(evidence.name + '-candidate')
        if evidence.exists():shutil.rmtree(evidence)
        shutil.copytree(folder,evidence,ignore=lambda directory,names:[name for name in names
            if not (Path(directory)/name).is_file() and not (Path(directory)/name).is_dir()])
        require(result['StatusCode']==0,logs)
        if candidate_images:
            print(json.dumps({**json.loads(logs), 'candidate_images': candidate_images}, ensure_ascii=False))
        else:
            print(logs.strip())
    finally:
        if container:container.remove(force=True)
        if candidate_assets:
            candidate_assets.cleanup()
        shutil.rmtree(folder)


if __name__=='__main__':
    main()
