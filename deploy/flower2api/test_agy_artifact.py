"""用合成官方归档验证 AGY 1.6.1 执行体准备与单 V2 登记包交付，全部断开外部下载。"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agy_artifact as artifact


class AgyArtifactTests(unittest.TestCase):
    """覆盖官方 1.6.1 归档校验、成员限制、退役版本拒收与原子交付边界。"""

    def setUp(self) -> None:
        """准备独立小型官方 1.6.1 归档和固定摘要。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = b'synthetic-161-image' * 220
        self.source = self.root / 'official.tar.gz'
        self._pack(self.source, [('antigravity', self.image)])
        self.archive = self.source.read_bytes()
        constants = patch.multiple(artifact,
            CANDIDATE_161_ARCHIVE_BYTES=len(self.archive),
            CANDIDATE_161_ARCHIVE_SHA256=hashlib.sha256(self.archive).hexdigest(),
            CANDIDATE_161_BYTES=len(self.image),
            CANDIDATE_161_SHA256=hashlib.sha256(self.image).hexdigest(),
            BLOCK=1024)
        constants.start()
        self.addCleanup(constants.stop)

    @staticmethod
    def _pack(path: Path, entries: list[tuple[str, bytes]]) -> None:
        """生成包含指定普通成员的测试 tar.gz。@param path 输出路径。@param entries (成员名, 内容)。@return 无。"""
        with tarfile.open(path, 'w:gz') as packed:
            for name, payload in entries:
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                packed.addfile(info, io.BytesIO(payload))

    def test_prepare_candidate_verifies_local_and_downloaded_archive(self) -> None:
        """本地与远端下载的 1.6.1 官方归档均经双层校验后原子落盘，并拒绝已退役 1.5.20 与 CLI 写入仅 1.6.1 环境变量。@return 无。"""
        with patch.object(artifact, 'urlopen') as download:
            binary = artifact.prepare_candidate(self.root / 'local', self.source)
            self.assertEqual(self.image, binary.read_bytes())
            self.assertEqual('agy-1.6.1', binary.name)
            download.assert_not_called()
        with patch.object(artifact, 'urlopen', return_value=io.BytesIO(self.archive)) as download:
            binary = artifact.prepare_candidate(self.root / 'downloaded')
            download.assert_called_once_with(artifact.CANDIDATE_161_URL, timeout=60)
            self.assertEqual('agy-1.6.1', binary.name)
            self.assertEqual(self.image, binary.read_bytes())
        for retired in ('1.5.20', '1.5.9', 'all'):
            with self.subTest(version=retired), self.assertRaisesRegex(ValueError, '不受支持'):
                artifact.prepare_candidate(self.root / f'retired-{retired}', self.source, version=retired)
        env_file = self.root / 'github.env'
        with patch.dict(os.environ, {'GITHUB_ENV': str(env_file)}, clear=False), \
                patch.object(sys, 'argv', ['agy_artifact.py', 'prepare-candidate',
                                           '--directory', str(self.root / 'cli-out'),
                                           '--source', str(self.source)]):
            artifact.main()
        env_lines = env_file.read_text().splitlines()
        self.assertEqual(1, len(env_lines))
        self.assertTrue(env_lines[0].startswith('V3_AGY_NATIVE_161_ASSET='))
        self.assertTrue(env_lines[0].endswith('/agy-1.6.1'))

    def test_changed_archive_or_binary_digest_never_publishes_output(self) -> None:
        """外层归档摘要、内层执行体摘要或成员名不符均拒绝交付。@return 无。"""
        for field in ('CANDIDATE_161_ARCHIVE_SHA256', 'CANDIDATE_161_SHA256'):
            with self.subTest(field=field), patch.object(artifact, field, '0' * 64):
                with self.assertRaises(ValueError):
                    artifact.prepare_candidate(self.root / f'bad-{field}', self.source)
                self.assertFalse((self.root / f'bad-{field}/agy-1.6.1').exists())
        wrong_member = self.root / 'wrong-member.tar.gz'
        self._pack(wrong_member, [('unexpected', self.image)])
        raw = wrong_member.read_bytes()
        with patch.multiple(artifact, CANDIDATE_161_ARCHIVE_BYTES=len(raw),
                            CANDIDATE_161_ARCHIVE_SHA256=hashlib.sha256(raw).hexdigest()):
            with self.assertRaises(ValueError):
                artifact.prepare_candidate(self.root / 'bad-member', wrong_member)
        self.assertFalse((self.root / 'bad-member/agy-1.6.1').exists())

    def test_download_failure_leaves_no_accepted_output(self) -> None:
        """下载中断不留下任何已接受的执行体。@return 无。"""
        with patch.object(artifact, 'urlopen', side_effect=OSError('synthetic disconnect')):
            with self.assertRaises(OSError):
                artifact.prepare_candidate(self.root / 'interrupted')
        self.assertEqual([], list((self.root / 'interrupted').iterdir()))


class AgyRegistrationTests(unittest.TestCase):
    """验证正式源码交付的登记配套及原子输出。"""

    def test_supervisors_receive_a_full_gateway_request(self) -> None:
        """核对 100 MiB 正文及其额外元数据能完整到达 V2 监督器的提交入口。@return 无。"""
        program = r"""
import importlib
import sys
from unittest.mock import Mock, patch
sys.path[:0] = sys.argv[1:3]
module = importlib.import_module('agy_runtime.' + sys.argv[3])
owner = Mock()
with patch.object(module, 'TuiSupervisor', return_value=owner), patch.object(module, 'read_private'), patch.object(sys, 'argv', ['supervisor', '--config', 'unused']):
    assert module.main() == 0
owner.submit.assert_called_once()
value = owner.submit.call_args.args[0]
assert len(value['body']['contents'][0]['parts'][0]['text']) == int(sys.argv[4])
assert not any(call.args[0] == 'rejected' for call in owner.emit.call_args_list)
"""
        prefix = b'{"contents":[{"parts":[{"text":"'
        suffix = b'"}]}]}'
        text_bytes = 100 * 1024 * 1024 - len(prefix) - len(suffix)
        platform = artifact.REPO / 'services/orchestrator'
        root = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        with tempfile.TemporaryFile() as stream:
            stream.write(b'{"schema_version":1,"type":"submit","body":' + prefix)
            block = b'x' * (1024 * 1024)
            blocks, tail = divmod(text_bytes, len(block))
            for _ in range(blocks):
                stream.write(block)
            stream.write(block[:tail] + suffix + b'}\n')
            stream.seek(0)
            subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program,
                            str(root), str(platform), 'tui_supervisor', str(text_bytes)], stdin=stream, check=True)

    def test_tui_candidate_keeps_equivalent_text_and_tool_identity(self) -> None:
        """在独立解释器核对候选的提示词、正文和回填前缀合同。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import sys
from pathlib import Path

sys.path[:0] = sys.argv[1:]
from agy_runtime import system_prompt
from agy_runtime.contract import InputError
from agy_runtime.interactive import text_turn
from agy_runtime.tui_supervisor import _history_key

simple = {'role': 'user', 'parts': [{'text': '甲乙\n丙'}]}
split = {'parts': [{'text': '甲', 'thought': False}, {'text': '乙\r'}, {'text': '\n丙'}]}
body = {'contents': [split], 'safetySettings': [], 'generationConfig': {
    'candidateCount': 1, 'responseMimeType': 'text/plain', 'stopSequences': []}}
assert text_turn(body) == ('甲乙\n丙', [])
from agy_runtime.interactive import native_text
# 原厂 1.5.20 断网实测：颜色码整段及控制、格式、私用字符丢弃，单独回车换行，制表符为四个空格，组合符和空格类保留。
assert native_text('  a\x1b[2mb\x1b[22mc|H\x1bI|d\re|x\ty|F\u200bG|\U0001F468\u200d\U0001F469|e\u0301|o\u00a0p|C\ufffdD\ue000\n\n') == \
    'abc|HI|d\ne|x    y|FG|\U0001F468\U0001F469|e\u0301|o\u00a0p|CD'
# 原厂按 Unicode 17.0 判定未分配：15.1 至 17.0 新增的字符保留，18.0 新增、未分配、非字符和私用字符丢弃。
kept = 'x\U0001FAE9\U0001FABE\U0002EBF0a\u0897\U00033479|'
assert native_text(kept + '\U0001FAFA\u0378\U00040000\ufdd0\U0010FFFF\U000F0000y') == kept + 'y'
from agy_runtime import unicode17
assert len(unicode17.RANGES) == 735 and sum(end - start + 1 for start, end in unicode17.RANGES) == 814730
assert all(unicode17.unassigned(code) for code in [*range(0xFDD0, 0xFDF0), *(plane << 16 | 0xFFFE for plane in range(17)),
                                                    *(plane << 16 | 0xFFFF for plane in range(17))])
compact = '<local-command-stdout>\x1b[2mCompacted (ctrl+o to see full summary)\x1b[22m</local-command-stdout>'
assert native_text(native_text(compact)) == native_text(compact)
# 压缩输出与问题合并为同一用户轮。用户轮按原厂记录核对，模型轮是原生输出，保持原文。
assert text_turn({'contents': [{'parts': [{'text': compact}, {'text': '\n看看进度\t'}]},
                               {'role': 'model', 'parts': [{'text': '回复\t保留'}]}, {'parts': [{'text': '继续\n'}]}]}) == (
    '继续', ['<local-command-stdout>Compacted (ctrl+o to see full summary)</local-command-stdout>\n看看进度', '回复\t保留'])
for limit in (1, 65536):
    config = {**body['generationConfig'], 'maxOutputTokens': limit}
    assert text_turn({**body, 'generationConfig': config}) == ('甲乙\n丙', [])
assert _history_key([simple]) == _history_key([split])
call = {'role': 'model', 'parts': [{'functionCall': {'name': 'lookup', 'id': 'original'}}]}
other = {'role': 'model', 'parts': [{'functionCall': {'name': 'lookup', 'id': 'other'}}]}
assert _history_key([simple, call]) == _history_key([split, call])
assert _history_key([simple, call]) != _history_key([split, other])
from agy_runtime.tui_caller_tools import tool_definitions
def declarations(**options):
    return {'tools':[{'functionDeclarations':[{'name':'lookup', **options}]}]}
assert tool_definitions(declarations(behavior='BLOCKING')) == tool_definitions(declarations())
try:
    tool_definitions(declarations(behavior='NON_BLOCKING'))
except InputError as exc:
    assert exc.field == '/body/tools/0/functionDeclarations/0/behavior'
else:
    raise AssertionError('分块工具不能被改成一次性 MCP 调用')
for invalid in ({**body, 'generationConfig': {'candidateCount': True}},
                {**body, 'generationConfig': {'maxOutputTokens': 65536, 'stopSequences': ['']}},
                {**body, 'contents': [{'parts': [{'text': '甲', 'thoughtSignature': 'YWJj'}]}]}):
    try:
        text_turn(invalid)
    except InputError:
        pass
    else:
        raise AssertionError('有业务含义的参数不能当作默认值')

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'
policy = {**system_prompt.default_policy(), 'enabled': True, 'user_reminder_index': 0}
system, turns, receipt, index = system_prompt.prepare_system('ABC', body['contents'], policy)
assert system == system_prompt.REMINDER_SYSTEM_INSTRUCTION and index == 0
assert turns[0]['parts'][-1]['text'] == '<system-reminder>\nΑΒС\n</system-reminder>'
assert receipt['source'] == 'cortex_user_reminder' and receipt['replaced_codepoints'] == 3
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
            check=True)

    def test_candidate_subagent_prompt_combines_with_existing_prompts(self) -> None:
        """分别核对 V1 和 V2 的附加提示落点、原生默认与合并回执。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        account = artifact.REPO / 'services/sender/crates/sender-protocol/src/model.rs'
        instruction = account.read_text().split('const CLAUDE_SUBAGENT_INSTRUCTION:', 1)[1].split('"', 2)[1]
        program = r"""
import copy
import sys
from itertools import product
from pathlib import Path

sys.path[:0] = sys.argv[1:3]
from agy_runtime import system_prompt
from agy_runtime.progress_prompt import PROGRESS_INSTRUCTION, REMINDER_CONTEXT
from agy_runtime.subagent_prompt import SUBAGENT_INSTRUCTION

assert SUBAGENT_INSTRUCTION == sys.argv[3]
system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'
contents = [{'role': 'user', 'parts': [{'functionResponse': {'name': 'Read'}}, {'text': '工具混排'}]},
            {'role': 'user', 'parts': [{'text': '继续处理'}]}]
original = copy.deepcopy(contents)
system = '客户端规则'
base = system_prompt.default_policy()
positions = ('system', 'user_reminder')
for progress, subagent in product(('off', *positions), positions):
    policy = {**base, 'progress_prompt': progress, 'subagent_prompt': subagent}
    submitted, projected, report, index = system_prompt.prepare_system(system, contents, policy)
    by_position = {position: [text for mode, text in ((progress, PROGRESS_INSTRUCTION),
        (subagent, SUBAGENT_INSTRUCTION)) if mode == position] for position in positions}
    assert submitted == '\n\n'.join([system, *by_position['system']])
    assert report['progress_prompt_applied'] == progress and report['subagent_prompt_applied'] == subagent
    assert report['subagent_prompt'] == subagent
    reminders = by_position['user_reminder']
    if reminders:
        assert index == 1 and projected[0] == contents[0]
        assert projected[1]['parts'] == [*contents[1]['parts'],
            {'text': '<system-reminder>\n' + '\n\n'.join(reminders) + '\n</system-reminder>'}]
    else:
        assert index is None and projected == contents

for subagent in positions:
    submitted, projected, report, index = system_prompt.prepare_system('', contents, {**base, 'subagent_prompt': subagent})
    assert submitted == ''
    assert (report['subagent_prompt_applied'], index) == (('off', None) if subagent == 'system' else ('user_reminder', 1))
    if index is not None:
        assert projected[index]['parts'][-1]['text'] == f'<system-reminder>\n{SUBAGENT_INSTRUCTION}\n</system-reminder>'

policy = {**base, 'progress_prompt': 'user_reminder', 'subagent_prompt': 'user_reminder', 'user_reminder_index': 1}
submitted, projected, report, index = system_prompt.prepare_system(system, contents, policy)
assert submitted == REMINDER_CONTEXT and index == 1 and report['source'] == 'cortex_user_reminder'
assert projected[1]['parts'][-1]['text'] == '\n'.join(('<system-reminder>',
    '\n\n'.join((system, PROGRESS_INSTRUCTION, SUBAGENT_INSTRUCTION)), '</system-reminder>'))
submitted, _, report, index = system_prompt.prepare_system(system, contents, {**policy, 'subagent_prompt': 'system'})
assert submitted == REMINDER_CONTEXT + '\n\n' + SUBAGENT_INSTRUCTION
_, _, report, index = system_prompt.prepare_system('', contents[:1], {**base, 'subagent_prompt': 'user_reminder'})
assert report['subagent_prompt_applied'] == 'off' and index is None
assert contents == original
"""
        root = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(root),
                        str(orchestrator), instruction], check=True)

    def test_tui_live_tool_defaults_require_original_receipt(self) -> None:
        """核对实时阻塞回填的显式默认值、重复回执和拒绝后的可恢复性。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from threading import Condition, Event
from types import SimpleNamespace
import sys
import time
sys.path[:0] = sys.argv[1:]
from agy_runtime.tui_supervisor import TuiSupervisor, _history_key
owner = TuiSupervisor.__new__(TuiSupervisor)
owner.condition, owner.controls, owner.receipts = Condition(), {}, {}
events = []
owner.emit = lambda kind, *args, **fields: events.append((kind, fields.get('code')))
rows = [{'role':'user','parts':[{'text':'原问题'}]}]
call = {'name':'lookup', 'id':'only-one', 'args':{}}
model = {'role':'model','parts':[{'functionCall':call}]}
job = SimpleNamespace(api_token_id=1, calls=[call], receipt=None, following=None, until=time.monotonic()+60,
    cancelled=Event(), park_requested=False, text_followup=False, model_key=_history_key([model]),
    value={'input_prefix':(len(rows), _history_key(rows)), 'tool_definitions':[]})
owner.jobs = {'source':job}
def finish(*, notes=(), before_result=False, **settings):
    result = {'name':'lookup','id':'only-one','response':{'ok':True}, **settings}
    parts = [{'functionResponse':result}]
    parts = [*notes, *parts] if before_result else [*parts, *notes]
    body = {'contents':[*rows, model, {'role':'user','parts':parts}]}
    done = Event()
    owner.finish_tools({'request_id':'test','previous_request_id':'source','api_token_id':1,'body':body}, done)
    assert done.is_set()
    return events[-1][0]
for bad in ({'willContinue':True}, {'willContinue':0}, {'scheduling':'SILENT'}, {'parts':[{'text':'额外内容'}]}, {'id':'other'}):
    assert finish(**bad) == 'control_error' and job.receipt is None
settings = {'willContinue':False,'scheduling':'WHEN_IDLE','parts':[]}
assert finish(**settings) == 'tools_finished'
first = job.receipt
assert finish(**settings) == 'tools_finished' and job.receipt is first
assert first[1] == [{'id':'only-one','name':'lookup','response':{'ok':True}}]
job.receipt = None
notes = ({'text':'请看最新代码'}, {'text':'，继续原任务。'})
assert finish(notes=notes) == 'control_error' and job.receipt is None
job.text_followup = True
assert finish(notes=notes, before_result=True) == 'control_error' and job.receipt is None
assert finish(notes=notes) == 'tools_finished'
followup = job.receipt
assert followup[1] == [{'id':'only-one','name':'lookup','response':{'ok':True},
                        'user_followup':'请看最新代码，继续原任务。'}]
assert finish(notes=notes) == 'tools_finished' and job.receipt is followup
assert finish(notes=({'text':'另一个问题'},)) == 'control_error' and job.receipt is followup
job.following = object()
assert finish(notes=notes) == 'tools_finished' and job.receipt is followup
assert finish(notes=({'text':'另一份提交'},)) == 'control_error'
assert events[-1][1] == 'agy_tui_session_busy'
job.following = None
job.cancelled.set()
assert finish(notes=notes) == 'control_error'
assert events[-1][1] == 'agy_tui_history_cancelled'
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
            check=True)

    def test_tui_missing_turn_and_managed_refresh_relay(self) -> None:
        """核对原作业缺失的独立错误码、受管刷新代答以及其余目标的原样转发。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import json, socket, ssl, sys, tempfile, threading, time
from pathlib import Path
from threading import Condition, Event
sys.path[:0] = sys.argv[1:]
from agy_runtime.contract import InputError
from agy_runtime.credentials import MANAGED_REFRESH_TOKEN, TOKEN_PATH, publish_access_document, read_access_document
from agy_runtime.token_relay import TokenRelay
from agy_runtime.tui_supervisor import TuiSupervisor
owner = TuiSupervisor.__new__(TuiSupervisor)
owner.condition, owner.controls, owner.receipts, owner.jobs = Condition(), {}, {}, {}
events = []
owner.emit = lambda kind, *args, **fields: events.append((kind, fields))
body = {'contents':[{'role':'user','parts':[{'text':'原问题'}]}]}
owner.finish_tools({'request_id':'test','previous_request_id':'gone','api_token_id':1,'body':body}, Event())
assert events[-1] == ('control_error', {'code':'previous_tool_turn_missing'}), events
owner.receipts['closed'] = (2, 'other', time.monotonic() + 60)
owner.finish_tools({'request_id':'test','previous_request_id':'closed','api_token_id':1,'body':body}, Event())
assert events[-1] == ('control_error', {'code':'tool_completion_failed'}), events

def snapshot(access, seconds, generation):
    return {'account_id':1, 'credential_generation':generation, 'access_token':access,
            'expires_at':int((time.time() + seconds) * 1000), 'email':'synthetic@example.test'}
owner.refresh_snapshot = None
owner._record_refresh(snapshot('at-2', 600, 2))
owner._record_refresh(snapshot('at-1', 3600, 1))
assert owner.refresh_snapshot['access_token'] == 'at-2'
owner._record_refresh(snapshot('at-2b', 900, 2))
assert owner.refresh_snapshot['access_token'] == 'at-2b'

with tempfile.TemporaryDirectory() as folder:
    home = Path(folder)
    publish_access_document(home, snapshot('at-file', 600, 1), managed_refresh=True)
    assert read_access_document(home)['token']['refresh_token'] == MANAGED_REFRESH_TOKEN
    document = json.loads((home / TOKEN_PATH).read_text())
    document['token']['refresh_token'] = 'real-refresh-token'
    (home / TOKEN_PATH).write_text(json.dumps(document))
    try:
        read_access_document(home)
    except ValueError:
        pass
    else:
        raise AssertionError('业务副本接受了真实刷新令牌')

heads = []
upstream = socket.create_server(('127.0.0.1', 0))
def proxy():
    connection, _ = upstream.accept()
    raw = b''
    while not raw.endswith(b'hello'):
        raw += connection.recv(4096)
    head, _, rest = raw.partition(b'\r\n\r\n')
    heads.append(head + b'\r\n\r\n')
    connection.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n' + rest)
    connection.close()
threading.Thread(target=proxy, daemon=True).start()
current = {'value': snapshot('at-relay', 3600, 3)}
relay = TokenRelay('http://127.0.0.1:%d' % upstream.getsockname()[1], lambda: current['value'])
host, port = relay.url.rsplit(':', 1)[0][7:], int(relay.url.rsplit(':', 1)[1])
with socket.create_connection((host, port)) as tunnel:
    tunnel.sendall(b'CONNECT example.test:443 HTTP/1.1\r\nHost: example.test:443\r\n\r\nhello')
    reply = b''
    while not reply.endswith(b'hello'):
        reply += tunnel.recv(4096)
assert heads == [b'CONNECT example.test:443 HTTP/1.1\r\nHost: example.test:443\r\n\r\n'], heads

# 只重试用户信息的建连。已交付隧道中断、代理认证拒绝和模型端点都不重放。
for target, statuses in (
        (b'www.googleapis.com', [503, 200]), (b'www.googleapis.com', [503, 503]),
        (b'www.googleapis.com', [407]), (b'cloudcode-pa.googleapis.com', [503])):
    attempts = []
    request = b'CONNECT ' + target + b':443 HTTP/1.1\r\nHost: ' + target + b':443\r\n\r\n'
    def handshake():
        for code in statuses:
            connection, _ = upstream.accept()
            with connection:
                raw = b''
                while b'\r\n\r\n' not in raw:
                    chunk = connection.recv(4096)
                    if not chunk:
                        return
                    raw += chunk
                attempts.append(raw)
                connection.sendall(b'HTTP/1.1 ' + str(code).encode() + b' Test\r\n\r\n')
    worker = threading.Thread(target=handshake, daemon=True)
    worker.start()
    with socket.create_connection((host, port), timeout=3) as tunnel:
        tunnel.sendall(request)
        reply = tunnel.makefile('rb').readline()
        assert reply == b'HTTP/1.1 ' + str(statuses[-1]).encode() + b' Test\r\n', reply
    worker.join(3)
    assert not worker.is_alive() and attempts == [request] * len(statuses), attempts

def through(proxy_relay, extra=b''):
    address = proxy_relay.url.rsplit(':', 1)
    with socket.create_connection((address[0][7:], int(address[1]))) as tunnel:
        tunnel.sendall(b'CONNECT example.test:443 HTTP/1.1\r\nHost: example.test:443\r\n' + extra + b'\r\nhello')
        reply = b''
        while not reply.endswith(b'hello'):
            reply += tunnel.recv(4096)
    return reply

# 账号代理带认证时由本机代理补上凭据，原生进程自带的代理认证不外传。
threading.Thread(target=proxy, daemon=True).start()
authorized = TokenRelay('http://user%%40x:p%%3Ass@127.0.0.1:%d' % upstream.getsockname()[1], lambda: None)
through(authorized, b'Proxy-Authorization: Basic Y2xpZW50\r\n')
authorized.close()
assert heads[-1] == (b'CONNECT example.test:443 HTTP/1.1\r\nProxy-Authorization: Basic dXNlckB4OnA6c3M=\r\n'
                     b'Host: example.test:443\r\n\r\n'), heads[-1]

def exact(connection, size):
    data = b''
    while len(data) < size:
        data += connection.recv(size - len(data))
    return data
socks_seen = []
socks = socket.create_server(('127.0.0.1', 0))
def socks_proxy():
    connection, _ = socks.accept()
    assert exact(connection, 4) == b'\x05\x02\x00\x02'
    connection.sendall(b'\x05\x02')
    _, size = exact(connection, 2)
    user = exact(connection, size)
    password = exact(connection, exact(connection, 1)[0])
    connection.sendall(b'\x01\x00')
    assert exact(connection, 4) == b'\x05\x01\x00\x03'
    name = exact(connection, exact(connection, 1)[0])
    target = int.from_bytes(exact(connection, 2), 'big')
    socks_seen.append((user, password, name, target))
    connection.sendall(b'\x05\x00\x00\x01' + bytes(4) + bytes(2))
    connection.sendall(exact(connection, 5))
    connection.close()
threading.Thread(target=socks_proxy, daemon=True).start()
socks_relay = TokenRelay('socks5h://agy:secret@127.0.0.1:%d' % socks.getsockname()[1], lambda: None)
assert through(socks_relay) == b'HTTP/1.1 200 Connection Established\r\n\r\nhello'
socks_relay.close()
assert socks_seen == [(b'agy', b'secret', b'example.test', 443)], socks_seen

def refresh(token):
    context = ssl.create_default_context(cafile=str(relay.ca_file))
    with socket.create_connection((host, port)) as tunnel:
        tunnel.sendall(b'CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\n\r\n')
        assert tunnel.recv(4096).startswith(b'HTTP/1.1 200')
        with context.wrap_socket(tunnel, server_hostname='oauth2.googleapis.com') as secured:
            form = ('grant_type=refresh_token&refresh_token=' + token).encode()
            secured.sendall(b'POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\nContent-Type: '
                            b'application/x-www-form-urlencoded\r\nContent-Length: %d\r\n\r\n' % len(form) + form)
            raw = b''
            while b'\r\n\r\n' not in raw or not raw.rstrip().endswith(b'}'):
                raw += secured.recv(4096)
    status = int(raw.split(b' ', 2)[1])
    return status, json.loads(raw.split(b'\r\n\r\n', 1)[1])
status, value = refresh(MANAGED_REFRESH_TOKEN)
assert status == 200 and value['access_token'] == 'at-relay' and 3500 < value['expires_in'] <= 3600, value
assert refresh('real-refresh-token')[0] == 400
assert relay.refused_at is None and not relay.refused_since(0)
current['value'] = snapshot('at-expiring', 30, 4)
before_refusal = time.monotonic()
assert refresh(MANAGED_REFRESH_TOKEN) == (400, {'error':'invalid_grant','error_description':'managed credential unavailable'})
# 只有缺少可用凭据的拒绝参与诊断归因，错误的刷新令牌不算。
assert relay.refused_since(before_refusal) and not relay.refused_since(time.monotonic())
current['value'] = None
assert refresh(MANAGED_REFRESH_TOKEN)[0] == 400
assert relay.served == 1
assert not (relay.folder / 'key.pem').exists()
relay.close()
assert not relay.folder.exists()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
            check=True)

    def test_tui_only_accepts_empty_suggestions_with_verified_completion(self) -> None:
        """核对原生成功留空及普通空回复的归属边界。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from hashlib import sha256

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, tui_supervisor
from agy_runtime.contract import InputError

prompt = '[SUGGESTION MODE: 合成的完整建议请求]'
model = 'gemini-4-neon'
session = '42f70455-8f39-485a-9ccc-e2ce30be7aa5'
first = {'step_index': 1, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
         'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n'}
planner = {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
           'model': model, 'input_tokens': 39, 'cache_read_tokens': 11, 'output_tokens': 0}

def classify(text, messages=True):
    body = {'contents': [{'role': 'model', 'parts': [{'text': '此前回复'}]},
                         {'role': 'user', 'parts': [{'text': text}]}]}
    return tui_supervisor._messages_auxiliary({'body': body, 'messages_history': messages, 'tool_definitions': []}, text)

with patch.object(tui_supervisor, 'SUGGESTION_SHAS', frozenset((sha256(prompt.encode()).hexdigest(),))):
    assert classify(prompt) == 'suggestion'
    assert classify(prompt, messages=False) is None
    assert classify('[SUGGESTION MODE: 用户自己的问题]') is None
assert classify(tui_supervisor.LEGACY_SUGGESTION) == 'suggestion'

with tempfile.TemporaryDirectory() as directory:
    home = Path(directory)
    archive = home / interactive.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    archive.parent.mkdir(parents=True)

    def read(*rows, allow=True):
        archive.write_text(''.join(json.dumps(row) + '\n' for row in (first, *rows)))
        return interactive._answer(home, session, 0, prompt, model, allow_empty_suggestion=allow)[1]

    for row in (planner, {**planner, 'content': ''}):
        assert read(row) == {'session': session, 'step': 2, 'user_step': 1, 'text': '',
            'usage': {'promptTokenCount': 50, 'cachedContentTokenCount': 11},
            'output_tokens': 0, 'empty_suggestion': True}
        try:
            read(row, allow=False)
        except InputError as error:
            assert str(error) == 'agy_tui_unverified_answer'
        else:
            raise AssertionError('普通请求缺失正文时被当作成功')
    assert read({**planner, 'status': 'ERROR'}) is None
    assert read({**planner, 'content': '继续检查'})['text'] == '继续检查'
    assert 'empty_suggestion' not in read({**planner, 'tool_calls': [{'id': 'from-model'}]})
    empty_notice = {'step_index': 3, 'type': 'ERROR_MESSAGE', 'source': 'SYSTEM', 'status': 'DONE',
                    'error': interactive.EMPTY_MODEL_OUTPUT_ERROR}
    assert read(planner, empty_notice)['empty_suggestion'] is True
    repeated = read(planner, empty_notice, {**planner, 'step_index': 4}, {**empty_notice, 'step_index': 5})
    assert repeated['empty_suggestion'] is True and repeated['usage']['promptTokenCount'] == 100
    later = read(planner, empty_notice, {**planner, 'step_index': 4, 'content': '继续检查', 'output_tokens': 3})
    assert later['text'] == '继续检查' and later['output_tokens'] == 3 and 'empty_suggestion' not in later
    assert read(planner, empty_notice, {**planner, 'step_index': 4, 'status': 'ERROR'}) is None
    try:
        read(planner, {**empty_notice, 'error': 'other-model-failure'})
    except InputError as error:
        assert str(error) == 'agy_tui_native_error'
    else:
        raise AssertionError('其它原生错误被当作成功留空')
    try:
        read({**planner, 'model': 'other-model'})
    except InputError as error:
        assert str(error) == 'agy_tui_unverified_answer'
    else:
        raise AssertionError('不符的模型档案获得空建议确认')
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_streams_current_wal_text_before_archive_and_preserves_tool_tail(self) -> None:
        """核对生成中步骤的正文和首工具、完成档案的归属及读库故障回退。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive as tui

prompt = '同字面问题'
model = '合成型号'
session = str(uuid4())
tool = {'name': 'read', 'id': 'source-id', 'args': {'slot': 0}}

with TemporaryDirectory() as tmp:
    home = Path(tmp)
    transcript = home / tui.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    database = home / tui.TRANSCRIPT.parent / 'conversations' / (session + '.db')
    transcript.parent.mkdir(parents=True)
    database.parent.mkdir()
    with closing(sqlite3.connect(database)) as db:
        db.executescript('PRAGMA journal_mode=WAL;'
            'CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, step_format INTEGER, step_payload BLOB);'
            'CREATE TABLE trajectory_meta (cascade_id TEXT);')
        db.execute('INSERT INTO trajectory_meta VALUES (?)', (session,))
        db.commit()

        def row(step, kind='PLANNER_RESPONSE', source='MODEL', **fields):
            with transcript.open('a', encoding='utf-8') as output:
                value = dict(step_index=step, type=kind, source=source, model=model, status='DONE', **fields)
                output.write(json.dumps(value) + '\n')

        def store(step, text, raw_call=None):
            raw = text.encode()
            planner = b'\x0a' + bytes([len(raw)]) + raw + b'\x1a\x06hidden'
            if raw_call is not None:
                planner += b'\x3a' + bytes([len(raw_call)]) + raw_call
            payload = b'\xa2\x01' + bytes([len(planner)]) + planner
            db.execute('INSERT OR REPLACE INTO steps VALUES (?, 15, 8, 0, ?)', (step, payload))
            db.commit()

        same_user = '<USER_REQUEST>\n' + prompt + '\n</USER_REQUEST>\n'
        row(0, 'USER_INPUT', 'USER_EXPLICIT', content=same_user)
        row(1, content='历史答复')
        row(3, 'USER_INPUT', 'USER_EXPLICIT', content=same_user)

        actor = tui.Conversation.__new__(tui.Conversation)
        actor.home, actor.resume, actor.cursor = home, session, 1
        actor.prompt, actor.model, actor.worker_id = prompt, model, 'worker'
        actor.after_planner, actor.page_reader, actor.input_image_count = None, None, 0
        actor.caller = Mock()
        actor.caller.observe.return_value = [tool]
        project = Mock()

        def run(actions, project_tool=None):
            actor.terminal = SimpleNamespace(pending=False, prompt_submit_at=None, has_error_card=False,
                advance=lambda *_: next(actions)())
            with patch.object(tui, 'LIVE_TEXT_POLL_SECONDS', 0):
                return actor._wait(None, None, None, project, project_tool)

        def tool_finish():
            assert [c.args for c in project.call_args_list] == [
                (session, 'worker', '甲**乙**'), (session, 'worker', '丙')]
            row(4, content='甲**乙**丙。', tool_calls=[tool])

        waiting = run(iter([lambda: store(2, '旧活动步'), lambda: store(4, '甲**乙**'),
                            lambda: store(4, '甲**乙**丙'), tool_finish]))
        assert waiting['text'] == '。' and waiting['calls'] == [tool] and actor.after_planner == 4

        project.reset_mock()
        def following_finish():
            project.assert_called_once_with(session, 'worker', '续轮')
            row(6, content='续轮尾部')

        done = run(iter([lambda: store(4, '旧工具正文'), lambda: store(6, '续轮'), following_finish]))
        assert done['text'] == '尾部' and actor.cursor == 6

        actor.prompt, actor.after_planner = '下一问', None
        row(7, 'USER_INPUT', 'USER_EXPLICIT', content='<USER_REQUEST>\n下一问\n</USER_REQUEST>\n')
        project.reset_mock()
        with patch.object(tui.sqlite3, 'connect', side_effect=sqlite3.OperationalError('database is locked')):
            done = run(iter([lambda: store(8, '锁住的部分'), lambda: row(8, content='原档交付')]))
        project.assert_not_called()
        assert done['text'] == '原档交付' and actor.cursor == 8

        native = ('mcp_' + tui.SERVER + '_read').encode()
        raw_args = b'{"slot":0,"toolSummary":"read"}'
        raw_call = b'\x0a\x09source-id\x12' + bytes([len(native)]) + native + b'\x1a' + bytes([len(raw_args)]) + raw_args
        project.reset_mock()
        project_tool = Mock()
        actor.prompt = prompt
        row(9, 'USER_INPUT', 'USER_EXPLICIT', content=same_user)
        caller = tui.CallerTools(home, [{'name': 'read', 'description': '查记录',
            'inputSchema': {'type': 'object', 'properties': {}}}])
        actor.caller = caller
        try:
            def store_current():
                project_tool.assert_not_called()
                store(11, '', raw_call)

            def finish_calls():
                project_tool.assert_called_once_with(session, 'worker', tool)
                row(11, tool_calls=[tool])

            with patch.object(caller, 'observe', return_value=[tool]):
                done = run(iter([lambda: store(8, '', raw_call), lambda: store(11, '', raw_call[:-1]),
                    store_current, lambda: store(11, '', raw_call), finish_calls]), project_tool)
            project.assert_not_called()
            assert done['text'] == '' and done['calls'] == [tool] and actor.after_planner == 11

            project_tool.reset_mock()
            changed = {**tool, 'args': {'slot': 1}}
            with patch.object(caller, 'observe', return_value=[changed]):
                try:
                    run(iter([lambda: store(13, '', raw_call), lambda: row(13, tool_calls=[changed])]), project_tool)
                except tui.InputError as error:
                    assert str(error) == 'agy_tui_stream_mismatch'
                else:
                    raise AssertionError('工具参数变化后不得交付完成批次')
            project_tool.assert_called_once_with(session, 'worker', tool)
        finally:
            caller.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
            check=True)

    def test_tui_tool_budget_resources_and_agent_hint(self) -> None:
        """核对预算排序、代理指引和实际 stdio 资源响应。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
import json
from pathlib import Path
from subprocess import run
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive as tui
from agy_runtime.tui_caller_tools import CallerTools, eager_token_budget, has_lazy_tools

def declaration(name, details=''):
    return {'name': name, 'description': '合成工具', 'inputSchema': {'type': 'object', 'description': details}}

mixed = [declaration('Large', '甲😀' * 6000), declaration('Edit', 'e' * 45000),
         declaration('mcp__ext__tiny', 't' * 900),
         declaration('Wider', 'w' * 6200), declaration('Later', 'l' * 4000), declaration('First', 'f' * 4000),
         declaration('Read', 'r' * 45000), declaration('Small', 's' * 2100)]
mid_band = [declaration('Read', 'r' * 45000), declaration('Later', 'l' * 4000),
            declaration('First', 'f' * 4000), declaration('Small', 's' * 1200)]
with TemporaryDirectory() as temporary, patch.object(tui, 'publish_access_document'):
    assert eager_token_budget() == 17500
    assert has_lazy_tools(mid_band) is True
    with patch.object(tui, 'SOURCE_VERSION', '1.6.1'):
        assert eager_token_budget() == 19000
        assert has_lazy_tools(mid_band) is False
        with closing(CallerTools(Path(temporary), mixed)) as caller161:
            assert caller161.eager == {'Read', 'Later', 'First', 'Small'}
    folder = Path(temporary)
    system = '合成系统提示'
    _, work = tui._paths(folder, {}, system=system)
    agent = work / '.agents/agents' / (tui.AGENT_NAME + '.md')
    assert agent.read_text(encoding='utf-8') == tui.AGENT + system
    assert 'read_resource with ServerName="flowercaller" and Uri="schema://<toolName>"' in tui.LAZY_TOOL_HINT
    assert 'call_mcp_tool' in tui.LAZY_TOOL_HINT
    for definitions, eager in [([declaration('Read'), declaration('Small')], {'Read', 'Small'}),
                               (mixed, {'Read', 'Later', 'Small'})]:
        with closing(CallerTools(folder, definitions)) as caller:
            spec = tui.AGENT.replace('inheritMcp: false', 'inheritMcp: true')
            tui._paths(folder, {}, caller, system='')
            assert agent.read_text(encoding='utf-8') == spec
            home, _ = tui._paths(folder, {}, caller, system=system)
            assert agent.read_text(encoding='utf-8') == spec + system + tui.LAZY_TOOL_HINT
            server = json.loads((home / '.gemini/config/mcp_config.json').read_bytes())['mcpServers']['flowercaller']
            names = [item['name'] for item in definitions]
            assert server['tools'] == {name: {'eager': name in eager} for name in names}
            settings = json.loads((home / tui.TRANSCRIPT.parent / 'settings.json').read_bytes())
            assert settings['permissions']['allow'] == ['mcp(flowercaller/*)']
            assert 'read_file(*)' in settings['permissions']['deny']
            lazy = [name for name in names if name not in eager]
            assert has_lazy_tools(definitions) == bool(lazy)
            manifest = caller.folder / 'lazy.json'
            if not lazy:
                assert not manifest.exists()
                continue
            assert json.loads(manifest.read_bytes()) == sorted(lazy)
            requests = [('initialize', {'protocolVersion': '2024-11-05'}), ('resources/list', {}),
                        ('resources/read', {'uri': 'schema://Large'}), ('resources/read', {'uri': 'schema://Small'}),
                        ('resources/read', {'uri': 'schema://Unknown'}), ('resources/read', {'uri': 'file://Large'}),
                        ('tools/call', {'name': 'Small', 'arguments': []})]
            packets = ''.join(json.dumps({'jsonrpc': '2.0', 'id': index, 'method': method, 'params': params}) + '\n'
                              for index, (method, params) in enumerate(requests, 1))
            result = run([server['command'], *server['args']], input=packets, text=True, capture_output=True,
                         check=True, timeout=5)
            initialized, listed, long, short, *errors = map(json.loads, result.stdout.splitlines())
            assert initialized['result']['capabilities'] == {'tools': {}, 'resources': {}}
            assert listed['result']['resources'] == [
                {'uri': 'schema://' + name, 'name': name, 'mimeType': 'application/json'} for name in lazy]
            assert [error['error']['code'] for error in errors] == [-32601, -32601, -32601]
            for name, response in [('Large', long), ('Small', short)]:
                contents = response['result']['contents']
                assert (len(contents) > 1) == (name == 'Large')
                assert all(item['uri'] == 'schema://' + name and item['mimeType'] == 'application/json'
                           and 0 < len(item['text'].encode()) <= 8192 for item in contents)
                expected = next(item for item in definitions if item['name'] == name)
                assert ''.join(item['text'] for item in contents) == json.dumps(
                    expected, ensure_ascii=False, separators=(',', ':'))
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_mcp_names_reserve_space_for_the_cli_prefix(self) -> None:
        """验证长工具名登记、原工具身份、参数及 stdio 回填。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from select import select
import sqlite3
from subprocess import PIPE, Popen
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime.tool_schema import mcp_declarations
from agy_runtime.contract import InputError
from agy_runtime.tui_caller_tools import CallerTools, MCP_PREFIX, _match_arguments, _same_json, internal_tools_completed
from agy_runtime.tui_caller_stdio import __file__ as stdio_script

expected_args = {'nested': {'n': 10, 'zero': 0, 'flag': True}, 'text': '  甲\n乙 '}
equivalent_args = {'text': '  甲\n乙 ', 'nested': {'flag': True, 'zero': -0.0, 'n': 10.0},
                   'cache_control': {'type': 'ephemeral'}, 'caller': {'type': 'direct'}}
assert _same_json(expected_args, equivalent_args)
assert not _same_json(True, 1) and not _same_json(False, 0)
assert not _same_json(expected_args, {**equivalent_args, 'text': '甲\n乙'})
assert not _same_json(9007199254740992, 9007199254740992.0)

required_args = {'nested': {'a': 1}}
filled_args = {'nested': {'a': 1.0, 'b': False}, 'extra': 0}
assert _match_arguments(filled_args, required_args)
assert not _match_arguments(required_args, filled_args)
assert _match_arguments(required_args, filled_args, either_side=True)
assert _match_arguments(filled_args, required_args, either_side=True)
for left, right in (({'path': '/a'}, {'command': 'pwd'}),
                    ({'a': 1, 'b': 2}, {'a': 1, 'c': 3}),
                    ({'nested': [{'a': 1, 'b': 2}]}, {'nested': [{'a': 1, 'c': 3}]})):
    assert not _match_arguments(left, right, either_side=True)
    assert not _match_arguments(right, left, either_side=True)

long_names = ['mcp__' + 'n' * (size - 5) for size in (47, 48, 54, 64, 65)]
collision = 'fn_' + sha256(long_names[1].encode()).hexdigest()[:32]
definitions = [{'name': name, 'description': '合成工具',
    'inputSchema': {'type': 'object', 'properties': {'toolSummary': {'type': 'string'}}}}
    for name in [*long_names, collision]]
registered, _ = mcp_declarations(definitions)
assert [tool['name'] for tool in registered[:4]] == long_names[:4]
assert registered[4]['name'] != long_names[4]
definitions.append({'name': 'Lookup', 'description': '合成工具' * 5000, 'inputSchema': {'type': 'object'}})

def field(tag, value):
    size = len(value)
    length = bytearray()
    while size >= 128:
        length.append(size & 127 | 128)
        size >>= 7
    return tag + length + bytes([size]) + value

def raw_call(identity, name, arguments):
    return (field(b'\x0a', identity.encode()) + field(b'\x12', name.encode())
            + field(b'\x1a', json.dumps(arguments, ensure_ascii=False).encode()))

with TemporaryDirectory() as folder:
    home = Path(folder)
    caller = CallerTools(home, definitions)
    try:
        registered = json.loads((caller.folder / 'definitions.json').read_bytes())
        wire_names = [tool['name'] for tool in registered]
        assert len(wire_names) == len(set(wire_names))
        assert wire_names[0] == long_names[0] and wire_names[-2:] == [collision, 'Lookup']
        assert all(name != wire for name, wire in zip(long_names[1:], wire_names[1:]))
        assert caller.lazy == {'Lookup'}
        session, trajectory = str(uuid4()), str(uuid4())
        database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
        database.parent.mkdir(parents=True)
        planned, executions, wire_calls, expected, requests = [], [], [], [], []
        execution_steps = list(range(2 * (len(registered) - 1), 1, -2))
        for index, (declared, original) in enumerate(zip(registered[:-1], definitions[:-1]), 1):
            full = MCP_PREFIX + declared['name']
            assert len(full) <= 64
            arguments = {'toolSummary': '原始业务参数', 'count': 10}
            wired = {'arguments': arguments, 'toolSummary': '原厂摘要'}
            identity = f'fixture-call-{index}'
            raw = raw_call(identity, full, wired)
            public = {'id': identity, 'name': original['name'], 'args': arguments}
            assert caller.live_call(raw) == public
            planned.append(field(b'\x3a', raw))
            executed = {**wired, 'toolSummary': '原厂执行摘要', 'arguments': {**arguments, 'count': 10.0}}
            receipt = raw_call(identity, full, executed)
            executions.append((execution_steps[index - 1], field(b'\x22', receipt)))
            expected.append({**public, 'args': {**arguments, 'count': 10.0, 'optional': False}})
            wire_calls.append({'name': full, 'args': wired})
            requests.append({'name': declared['name'], 'arguments': {
                'arguments': expected[-1]['args'], 'toolSummary': '信箱摘要'}})
        for native_args, wire_args in [({'Arguments': {'count': 10}}, {'arguments': {'count': 10}}),
                                       ({}, {}), ({'Arguments': None}, {'arguments': None})]:
            identity = f'fixture-call-{len(expected) + 1}'
            args = {'ServerName': 'flowercaller', 'ToolName': 'Lookup', **native_args}
            raw = raw_call(identity, 'call_mcp_tool', args)
            public = {'id': identity, 'name': 'Lookup', 'args': native_args.get('Arguments') or {}}
            assert caller.live_call(raw) == public
            planned.append(field(b'\x3a', raw))
            execution_steps.append(max(execution_steps) + 2)
            executions.append((execution_steps[-1], field(b'\x22', raw)))
            expected.append(public)
            wire_calls.append({'name': 'call_mcp_tool', 'args': args})
            requests.append({'name': 'Lookup', **wire_args})
        builtin = {'name': 'manage_task', 'args': {}}
        raw = raw_call('builtin-id', 'manage_task', {})
        assert caller.live_call(raw) is None
        assert caller.live_call(raw_call('list-id', 'list_resources', {'ServerName': 'flowercaller'})) is None
        assert caller.live_call(raw_call('read-id', 'read_resource', {
            'ServerName': 'flowercaller', 'Uri': 'schema://Lookup'})) is None
        planned.insert(1, field(b'\x3a', raw))
        executions.append((3, field(b'\x22', raw)))
        transcript = [wire_calls[0], builtin, *wire_calls[1:]]
        with closing(sqlite3.connect(database)) as db:
            db.executescript('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_format INTEGER,'
                'status INTEGER, metadata BLOB, step_payload BLOB); CREATE TABLE trajectory_meta(cascade_id TEXT, trajectory_id TEXT);')
            db.execute('INSERT INTO trajectory_meta VALUES (?, ?)', (session, trajectory))
            db.execute('INSERT INTO steps VALUES (0, 15, 0, 3, NULL, ?)', (field(b'\xa2\x01', b''.join(planned)),))
            db.executemany('INSERT INTO steps VALUES (?, 132, 0, 3, ?, NULL)', executions)
            db.commit()

        with Popen([sys.executable, '-I', '-B', stdio_script, str(caller.folder)], stdin=PIPE, stdout=PIPE) as process:
            try:
                for index, params in enumerate(requests, 1):
                    packet = {'jsonrpc':'2.0','id':index,'method':'tools/call','params':{**params,
                        '_meta':{'antigravity.google/conversation_id':session,
                        'antigravity.google/root_conversation_id':session,
                        'progressToken':f'{trajectory}:{execution_steps[index - 1]}'}}}
                    process.stdin.write((json.dumps(packet) + '\n').encode())
                process.stdin.flush()
                until = monotonic() + 3
                while len(list(caller.folder.glob('call-*'))) < len(expected):
                    assert monotonic() < until, '原始 stdio 调用未全部到达'
                    sleep(.01)
                answer = {'session':session,'step':0,'native_calls':transcript}
                diagnostic = SimpleNamespace(facts={})
                observed = caller.observe(home, answer, diagnostic=diagnostic)
                assert observed == expected and type(observed[0]['args']['count']) is float
                assert diagnostic.facts == {'native_tool_arguments_aligned': True}
                assert internal_tools_completed(home, session, 0, max(execution_steps) + 1, transcript)
                foreign = caller.folder / 'call-foreign'
                foreign.write_text(json.dumps({'_meta': {
                    'antigravity.google/conversation_id': session, 'antigravity.google/root_conversation_id': session,
                    'progressToken': f'{uuid4()}:{execution_steps[0]}'}}))
                try:
                    caller.observe(home, answer)
                except InputError as error:
                    assert error.diagnostic_code == 'native_tool_trajectory'
                else:
                    raise AssertionError('不同轨迹进入原模型工具批次')
                finally:
                    foreign.unlink()
                for wrong_root, wrong_name, diagnostic in [
                        (str(uuid4()), wire_names[0], 'native_tool_conversation'),
                        (session, 'unknown-native-tool', 'native_tool_binding')]:
                    foreign.write_text(json.dumps({'name': wrong_name, 'arguments': {},
                        '_meta': {'antigravity.google/conversation_id': session,
                                  'antigravity.google/root_conversation_id': wrong_root,
                                  'progressToken': f'{trajectory}:{execution_steps[0]}'}}))
                    try:
                        caller.observe(home, answer)
                    except InputError as error:
                        assert error.diagnostic_code == diagnostic
                    else:
                        raise AssertionError('原厂调用越过本轮归属')
                    finally:
                        foreign.unlink()
                results = [{**call,'response':{'content':call['name']}} for call in expected]
                results[-1]['user_followup'] = '查看最新提交后继续。'
                caller.accept(results)
                while not caller.deliver():
                    assert monotonic() < until, '原始 stdio 回填未全部送达'
                    sleep(.01)
                assert select([process.stdout], [], [], 1)[0]
                returned = [json.loads(process.stdout.readline()) for _ in expected]
                assert {item['id']:item['result']['structuredContent'] for item in returned if item['id'] != len(expected)} == {
                    index:{'content':call['name']} for index, call in enumerate(expected[:-1],1)}
                mixed, = [item['result'] for item in returned if item['id'] == len(expected)]
                assert mixed == {'content': [
                    {'type':'text', 'text':'[工具结果之后的用户消息]\n查看最新提交后继续。'},
                    {'type':'text', 'text':expected[-1]['name']},
                ], 'isError':False}
            finally:
                process.terminate()
    finally:
        caller.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_caller_tools_unblocks_sequential_mcp_dispatch(self) -> None:
        """核对 AGY 1.5.20 串行逐笔派发多工具时首个绑定即交付整批，不会死锁超时。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
import copy
import json
from pathlib import Path
from select import select
import sqlite3
from subprocess import PIPE, Popen
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime.tui_caller_tools import CallerTools, MCP_PREFIX, internal_tools_completed
from agy_runtime.tui_caller_stdio import __file__ as stdio_script

definitions = [
    {'name': 'Read', 'description': '读文件', 'inputSchema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}},
    {'name': 'Edit', 'description': '改文件', 'inputSchema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}, 'replace_all': {'type': 'boolean'}}}},
    {'name': 'Lookup', 'description': '大定义工具' * 6000, 'inputSchema': {'type': 'object', 'properties': {'count': {'type': 'integer'}}}},
]

def field(tag, value):
    size = len(value)
    length = bytearray()
    while size >= 128:
        length.append(size & 127 | 128)
        size >>= 7
    return tag + length + bytes([size]) + value

def raw_call(identity, name, arguments):
    return (field(b'\x0a', identity.encode()) + field(b'\x12', name.encode())
            + field(b'\x1a', json.dumps(arguments, ensure_ascii=False).encode()))

with TemporaryDirectory() as folder:
    home = Path(folder)
    caller = CallerTools(home, definitions)
    try:
        assert caller.lazy == {'Lookup'}
        session, trajectory = str(uuid4()), str(uuid4())
        database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
        database.parent.mkdir(parents=True)

        read_full = MCP_PREFIX + 'Read'
        edit_full = MCP_PREFIX + 'Edit'
        planned_items = [
            raw_call('seq-1', read_full, {'file_path': '/a', 'toolSummary': '读 A'}),
            raw_call('builtin-1', 'manage_task', {}),
            raw_call('seq-2', edit_full, {'file_path': '/b', 'toolSummary': '改 B'}),
            raw_call('seq-3', 'call_mcp_tool', {'ServerName': 'flowercaller', 'ToolName': 'Lookup', 'Arguments': {'count': 2}}),
        ]
        transcript = [
            {'name': read_full, 'args': {'file_path': '/a', 'toolSummary': '读 A'}},
            {'name': 'manage_task', 'args': {}},
            {'name': edit_full, 'args': {'file_path': '/b', 'toolSummary': '改 B'}},
            {'name': 'call_mcp_tool', 'args': {'ServerName': 'flowercaller', 'ToolName': 'Lookup', 'Arguments': {'count': 2}}},
        ]
        with closing(sqlite3.connect(database)) as db:
            db.executescript('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_format INTEGER,'
                'status INTEGER, metadata BLOB, step_payload BLOB); CREATE TABLE trajectory_meta(cascade_id TEXT, trajectory_id TEXT);')
            db.execute('INSERT INTO trajectory_meta VALUES (?, ?)', (session, trajectory))
            db.execute('INSERT INTO steps VALUES (0, 15, 0, 3, NULL, ?)',
                       (field(b'\xa2\x01', b''.join(field(b'\x3a', item) for item in planned_items)),))
            # 模拟原厂串行执行：初始只落库第 1 个工具的执行步。
            db.execute('INSERT INTO steps VALUES (2, 132, 0, 3, ?, NULL)', (field(b'\x22', planned_items[0]),))
            db.commit()

        with Popen([sys.executable, '-I', '-B', stdio_script, str(caller.folder)], stdin=PIPE, stdout=PIPE) as process:
            try:
                def send_call(req_id, name, arguments, step):
                    packet = {'jsonrpc': '2.0', 'id': req_id, 'method': 'tools/call', 'params': {
                        'name': name, 'arguments': arguments,
                        '_meta': {'antigravity.google/conversation_id': session,
                                  'antigravity.google/root_conversation_id': session,
                                  'progressToken': f'{trajectory}:{step}'}}}
                    process.stdin.write((json.dumps(packet) + '\n').encode())
                    process.stdin.flush()

                until = monotonic() + 5
                # 只发第 1 个 MCP 调用；在收到第 1 个回包前不发第 2、3 个。
                send_call(1, 'Read', {'file_path': '/a', 'toolSummary': '信箱摘要'}, 2)
                while len(list(caller.folder.glob('call-*'))) < 1:
                    assert monotonic() < until, '第 1 个 stdio 调用未到达'
                    sleep(.01)

                answer = {'session': session, 'step': 0, 'native_calls': transcript}
                diagnostic = SimpleNamespace(facts={})
                observed = caller.observe(home, answer, diagnostic=diagnostic)
                assert observed == [
                    {'id': 'seq-1', 'name': 'Read', 'args': {'file_path': '/a'}},
                    {'id': 'seq-2', 'name': 'Edit', 'args': {'file_path': '/b'}},
                    {'id': 'seq-3', 'name': 'Lookup', 'args': {'count': 2}},
                ], observed
                assert diagnostic.facts == {'native_tool_arguments_aligned': True}
                snapshot = copy.deepcopy(observed)

                results = [
                    {'id': 'seq-1', 'name': 'Read', 'response': {'content': '文件 A'}},
                    {'id': 'seq-2', 'name': 'Edit', 'response': {'content': '已修改 B'}},
                    {'id': 'seq-3', 'name': 'Lookup', 'response': {'content': '查到 2 条'}, 'user_followup': '继续下一步'},
                ]
                caller.accept(results)
                assert caller.deliver() is False
                assert select([process.stdout], [], [], 2)[0], '第 1 个工具未在串行模式下立即收到回包'
                first_reply = json.loads(process.stdout.readline())
                assert first_reply['id'] == 1 and first_reply['result']['structuredContent'] == {'content': '文件 A'}

                # 收到第 1 个回包后，原厂才执行内置工具及第 2 个调用（并补齐可选默认字段）。
                edit_exec = raw_call('seq-2', edit_full, {'file_path': '/b', 'replace_all': False, 'toolSummary': '执行摘要'})
                with closing(sqlite3.connect(database)) as db:
                    db.execute('INSERT INTO steps VALUES (3, 132, 0, 3, ?, NULL)', (field(b'\x22', planned_items[1]),))
                    db.execute('INSERT INTO steps VALUES (4, 132, 0, 3, ?, NULL)', (field(b'\x22', edit_exec),))
                    db.commit()
                send_call(2, 'Edit', {'file_path': '/b', 'replace_all': False, 'toolSummary': '信箱摘要'}, 4)
                while len(list(caller.folder.glob('call-*'))) < 2:
                    assert monotonic() < until, '第 2 个 stdio 调用未到达'
                    sleep(.01)
                assert caller.deliver() is False
                assert select([process.stdout], [], [], 2)[0], '第 2 个工具未立即收到回包'
                second_reply = json.loads(process.stdout.readline())
                assert second_reply['id'] == 2 and second_reply['result']['structuredContent'] == {'content': '已修改 B'}
                # 后续增量绑定不得原地改写 observe() 已交付给宿主的列表。
                assert observed == snapshot

                # 收到第 2 个回包后，原厂再派发第 3 个按需加载工具。
                with closing(sqlite3.connect(database)) as db:
                    db.execute('INSERT INTO steps VALUES (6, 132, 0, 3, ?, NULL)', (field(b'\x22', planned_items[3]),))
                    db.commit()
                send_call(3, 'Lookup', {'count': 2}, 6)
                while len(list(caller.folder.glob('call-*'))) < 3:
                    assert monotonic() < until, '第 3 个 stdio 调用未到达'
                    sleep(.01)
                while not caller.deliver():
                    assert monotonic() < until, '整批串行回填未收口'
                    sleep(.01)
                assert select([process.stdout], [], [], 2)[0], '第 3 个工具未收到回包'
                third_reply = json.loads(process.stdout.readline())
                assert third_reply['id'] == 3 and third_reply['result'] == {
                    'content': [
                        {'type': 'text', 'text': '[工具结果之后的用户消息]\n继续下一步'},
                        {'type': 'text', 'text': '查到 2 条'},
                    ],
                    'isError': False,
                }
                assert caller.batch is None and caller.used_ids == {'seq-1', 'seq-2', 'seq-3'}
                assert internal_tools_completed(home, session, 0, 7, transcript)
            finally:
                process.terminate()
    finally:
        caller.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_legacy_capability_uses_frozen_agent_or_completed_native_tool(self) -> None:
        """核对缺少字段的旧会话能力、SQLite 归属及已确认末步。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive as tui
from agy_runtime.tui_caller_tools import session_mcp_capability

def field(tag, value):
    return tag + bytes([len(value)]) + value

def creation(flag, session, agent=tui.AGENT_NAME):
    mode = b'\x08' + bytes([flag])
    options = field(b'\x1a', mode)
    effective = field(b'\x22', options)
    config = field(b'\x92\x01', effective)
    return field(b'\x22', field(b'\x0a', agent.encode())) + field(b'\x32', session.encode()) + field(b'\x52', config)

def receipt(name, args=b'{}'):
    return field(b'\x22', field(b'\x0a', b'fixture-call')+field(b'\x12', name)+field(b'\x1a', args))

with TemporaryDirectory() as folder:
    home, session = Path(folder) / 'home', str(uuid4())
    database = home / tui.TRANSCRIPT.parent / 'conversations' / (session + '.db')
    database.parent.mkdir(parents=True)
    work = home.parent / 'work/.agents/agents'
    work.mkdir(parents=True)
    (work / (tui.AGENT_NAME + '.md')).write_text('inheritMcp: true\n')
    with closing(sqlite3.connect(database)) as db:
        db.executescript('CREATE TABLE trajectory_meta(cascade_id TEXT);'
                         'CREATE TABLE trajectory_metadata_blob(id TEXT PRIMARY KEY, data BLOB);'
                         'CREATE TABLE steps(idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER,'
                         'step_format INTEGER, metadata BLOB);')
        db.execute('INSERT INTO trajectory_meta VALUES (?)', (session,))

        def set_frozen(flag, owner=session, agent=tui.AGENT_NAME):
            db.execute("INSERT OR REPLACE INTO trajectory_metadata_blob VALUES ('main', ?)",
                       (creation(flag, owner, agent),))
            db.commit()

        def check():
            return session_mcp_capability(home, session, 10, tui.AGENT_NAME)

        set_frozen(0)
        assert check() is False
        set_frozen(1)
        assert check() is True
        set_frozen(1, str(uuid4()))
        assert check() is None
        set_frozen(1, agent='foreign-agent')
        assert check() is None
        db.execute('DROP TABLE trajectory_metadata_blob')
        # 仅在参数里提及名称、生成中的调用及确认点之后的动作均不提供能力证明。
        rows = [(2, 132, 3, 0, receipt(b'manage_task', b'{"text":"mcp_flowercaller_Read"}')),
                (4, 132, 8, 0, receipt(b'mcp_flowercaller_Read')),
                (6, 132, 3, 0, receipt(b'call_mcp_tool', b'{"ServerName":"foreign"}')),
                (11, 132, 3, 0, receipt(b'mcp_flowercaller_Read'))]
        db.executemany('INSERT INTO steps VALUES (?,?,?,?,?)', rows)
        db.commit()
        assert check() is None
        db.execute('UPDATE steps SET status=3 WHERE idx=4')
        db.commit()
        assert check() is True
        db.execute('UPDATE steps SET status=8 WHERE idx=4')
        for arguments, supported in [(b',"Arguments":[]', None), (b',"Arguments":{"count":1}', True),
                                     (b'', True), (b',"Arguments":null', True)]:
            args = b'{"ServerName":"flowercaller","ToolName":"Read"' + arguments + b'}'
            db.execute('UPDATE steps SET metadata=? WHERE idx=6', (receipt(b'call_mcp_tool', args),))
            db.commit()
            assert check() is supported
        db.execute('UPDATE trajectory_meta SET cascade_id=?', (str(uuid4()),))
        db.commit()
        assert check() is None
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_reads_final_reply_after_verified_manage_task(self) -> None:
        """核对 CLI 工具回执晚到、读库锁忙及旧纯文本检查点的续轮。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Timer
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive as tui, tui_caller_tools

prompt, model, session = '合成问题', '合成型号', str(uuid4())
user = {'step_index': 4, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
        'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n'}
tool = {'name': 'manage_task', 'args': {'status': 'done'}}
planner = {'step_index': 6, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
           'model': model, 'content': None, 'tool_calls': [tool], 'input_tokens': 10, 'cache_read_tokens': 2,
           'output_tokens': 3}
execution = {'step_index': 7, 'type': 'GENERIC', 'source': 'MODEL', 'status': 'DONE'}
reply = {'step_index': 8, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
         'model': model, 'content': '最终正文', 'input_tokens': 13, 'cache_read_tokens': 3, 'output_tokens': 5}

def field(tag, value):
    return tag + bytes([len(value)]) + value

def call(identity):
    return (field(b'\x0a', identity) + field(b'\x12', b'manage_task')
            + field(b'\x1a', b'{"status":"done"}'))

with TemporaryDirectory() as tmp:
    folder = Path(tmp)
    home = folder / 'home'
    transcript = home / tui.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    database = home / tui.TRANSCRIPT.parent / 'conversations' / (session + '.db')
    transcript.parent.mkdir(parents=True)
    database.parent.mkdir()
    with closing(sqlite3.connect(database)) as db:
        db.executescript('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER,'
            'step_format INTEGER, metadata BLOB, step_payload BLOB); CREATE TABLE trajectory_meta (cascade_id TEXT);')
        db.execute('INSERT INTO trajectory_meta VALUES (?)', (session,))
        db.execute('INSERT INTO steps VALUES (6, 15, 3, 0, NULL, ?)',
                   (field(b'\xa2\x01', field(b'\x3a', call(b'cli-call'))),))
        db.commit()

        def append(*rows):
            with transcript.open('a', encoding='utf-8') as output:
                output.writelines(json.dumps(row) + '\n' for row in rows)

        def record_execution(identity):
            db.execute('INSERT INTO steps VALUES (7, 132, 3, 0, ?, NULL)', (field(b'\x22', call(identity)),))
            db.commit()

        def finish():
            record_execution(b'cli-call')
            append(execution, reply)

        append(user)
        actor = tui.Conversation.__new__(tui.Conversation)
        actor.home, actor.resume, actor.cursor = home, session, 3
        actor.prompt, actor.model, actor.worker_id = prompt, model, 'worker'
        actor.after_planner, actor.page_reader, actor.input_image_count = None, None, 0
        actor.caller = Mock()
        actor.caller.observe.return_value = None
        actor.caller.live_call.return_value = None
        project_tool = Mock()
        actions = iter([lambda: append(planner), finish])
        actor.terminal = SimpleNamespace(pending=False, prompt_submit_at=None, has_error_card=False,
                                         advance=lambda *_: next(actions)())
        done = actor._wait(None, None, None, Mock(), project_tool)
        assert done['text'] == '最终正文' and done['step'] == 8 and actor.cursor == 8
        assert done['usage'] == {'promptTokenCount': 28, 'cachedContentTokenCount': 5}
        assert done['output_tokens'] == 8
        actor.caller.observe.assert_not_called()
        project_tool.assert_not_called()

        previous = {'phase': 'ready', 'session': session, 'step': 8, 'model': model, 'structured_history': False}
        history = [prompt, '最终正文']
        with patch.object(tui_caller_tools, 'sleep') as wait:
            tui.verify_history(folder, previous, history)
            wait.assert_not_called()

        db.execute('DELETE FROM steps WHERE idx=7')
        db.commit()
        with patch.object(tui_caller_tools, 'sleep', side_effect=lambda _: record_execution(b'cli-call')) as wait:
            assert tui._answer(home, session, 3, prompt, model)[1]['text'] == '最终正文'
            wait.assert_called_once()

        with closing(sqlite3.connect(database, check_same_thread=False)) as writer:
            writer.execute('BEGIN EXCLUSIVE')
            unlock = Timer(.2, writer.rollback)
            unlock.start()
            try:
                assert tui._answer(home, session, 3, prompt, model)[1]['text'] == '最终正文'
            finally:
                unlock.join()

        db.execute('DELETE FROM steps WHERE idx=7')
        db.commit()
        try:
            tui._answer(home, session, 3, prompt, model)
        except tui.InputError as error:
            assert str(error) == 'agy_tui_unverified_answer'
        else:
            raise AssertionError('缺少执行证明时不得交付后续模型正文')

        record_execution(b'other-call')
        with patch.object(tui_caller_tools, 'sleep') as wait:
            try:
                tui.verify_history(folder, previous, history)
            except tui.InputError as error:
                assert str(error) == 'agy_tui_history_mismatch'
            else:
                raise AssertionError('错配的执行证明不得进入历史')
            wait.assert_not_called()
        db.execute('DELETE FROM steps WHERE idx=7')
        db.commit()
        record_execution(b'cli-call')

        # 下一轮按旧纯文本检查点校验前缀，随后仍在同一原生会话交付。
        tui.verify_history(folder, previous, history)
        follow_prompt = '下一轮用户问题'
        append({**user, 'step_index': 9, 'content': f'<USER_REQUEST>\n{follow_prompt}\n</USER_REQUEST>\n'},
               {**reply, 'step_index': 10, 'content': '下一轮最终正文'})
        actor.prompt = follow_prompt
        actor.terminal.advance = lambda *_: None
        following = actor._wait(None, None, None, Mock(), project_tool)
        assert following['text'] == '下一轮最终正文' and actor.cursor == 10
        tui.verify_history(folder, {**previous, 'step': 10}, [*history, follow_prompt, following['text']])
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
            check=True)

    def test_tui_streams_after_verified_read_only_tool_errors(self) -> None:
        """核对原厂 ERROR 和 INVALID 回执后流式正文、留空终步及历史。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
from itertools import product
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive as tui

def field(tag, value):
    return tag + bytes([len(value)]) + value

for (name, status, result_status, args), final_text in product((
    ('list_resources', 7, 'ERROR', {'ServerName':'fixture'}),
    ('read_resource', 4, 'INVALID', {}),
), ('恢复后正文。', '', None)):
    with TemporaryDirectory() as directory:
        folder, session = Path(directory), str(uuid4())
        home = folder / 'home'
        transcript = home / tui.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
        database = home / tui.TRANSCRIPT.parent / 'conversations' / (session + '.db')
        transcript.parent.mkdir(parents=True)
        database.parent.mkdir()
        with closing(sqlite3.connect(database)) as db:
            db.executescript('PRAGMA journal_mode=WAL; CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER,'
                'status INTEGER, step_format INTEGER, metadata BLOB, step_payload BLOB);'
                'CREATE TABLE trajectory_meta(cascade_id TEXT);')
            db.execute('INSERT INTO trajectory_meta VALUES (?)', (session,))
            db.commit()
            call = (field(b'\x0a', b'fixture-call') + field(b'\x12', name.encode())
                    + field(b'\x1a', json.dumps(args).encode()))

            def row(idx, kind='PLANNER_RESPONSE', source='MODEL', status='DONE', **values):
                with transcript.open('a') as out:
                    out.write(json.dumps(dict(step_index=idx, type=kind, model='fixture-model',
                        source=source, status=status, **values)) + '\n')

            def planner(idx, text, status=8, raw=None):
                payload = field(b'\x0a', text.encode())
                if raw:
                    payload += field(b'\x3a', raw)
                db.execute('INSERT OR REPLACE INTO steps VALUES (?, 15, ?, 0, NULL, ?)',
                    (idx, status, field(b'\xa2\x01', payload)))
                db.commit()

            def execute():
                planner(1, '正在读取。', 3, call)
                tool = {'name': name}
                if args:
                    tool['args'] = args
                row(1, content='正在读取。', tool_calls=[tool])
                db.execute('INSERT INTO steps VALUES(2, 132, ?, 0, ?, NULL)', (status, field(b'\x22', call)))
                db.commit()
                row(2, 'GENERIC', status=result_status)
                planner(3, '恢复后正文' if final_text else '')

            def finish():
                assert [call.args[2] for call in project.call_args_list] == [
                    '正在', '读取。' + ('恢复后正文' if final_text else '')]
                row(3, content=final_text)

            row(0, 'USER_INPUT', 'USER_EXPLICIT', content='<USER_REQUEST>\n合成问题\n</USER_REQUEST>\n')
            actor = tui.Conversation.__new__(tui.Conversation)
            actor.home, actor.resume, actor.cursor = home, session, -1
            actor.prompt, actor.model, actor.worker_id = '合成问题', 'fixture-model', 'worker'
            actor.after_planner, actor.page_reader, actor.input_image_count = None, None, 0
            actor.caller = None
            actions = iter([lambda: planner(1, '正在'), execute, finish])
            actor.terminal = SimpleNamespace(pending=False, prompt_submit_at=None, has_error_card=False,
                                             advance=lambda *_: next(actions)())
            project = Mock()
            with patch.object(tui, 'LIVE_TEXT_POLL_SECONDS', 0):
                result = actor._wait(None, None, None, project)
            assert result['text'] == ('。' if final_text else '') and result['step'] == 3
            checkpoint = {'phase':'ready', 'session':session, 'model':actor.model, 'step':3, 'structured_history':False}
            public = ['合成问题', '正在读取。' + (final_text or '')]
            tui.verify_history(folder, checkpoint, public)
            db.execute('UPDATE steps SET status=8 WHERE idx=2')
            db.commit()
            try:
                tui.verify_history(folder, checkpoint, public)
            except tui.InputError as error:
                assert str(error) == 'agy_tui_history_mismatch'
            else:
                raise AssertionError('生成中步骤不得当作已返回的执行结果')
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_rejections_are_private_bounded_and_keep_control_events(self) -> None:
        """通过实际监督器协议核对拒绝归因、授权、持久化与原回执。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import io
import json
import stat
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import tui_supervisor as supervisor
from runtime_files import atomic_json

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 14, 'environment_id': '1' * 32, 'environment_generation': 68}
    config = {**binding, 'source_sha256': supervisor.interactive.SOURCE_SHA, 'memory_mib': 0,
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-binary'), 'capture_root': str(root / 'capture')}
    config_path = root / 'config.json'
    atomic_json(config_path, config)
    path = root / 'sessions' / 'input-rejections.json'
    row = {'role': 'user', 'parts': [{'text': 'synthetic-prompt-marker'}]}

    def submission(n, body, **flags):
        now = int(time.time() * 1000)
        return {'type': 'submit', 'schema_version': 1, **binding, 'request_id': str(UUID(int=n)),
                'credential_snapshot': {'account_id': 14, 'credential_generation': 1,
                    'access_token': 'synthetic-access-marker', 'expires_at': now + 60000,
                    'email': 'synthetic-marker@example.invalid'},
                'api_token_id': 3, 'model': 'gemini-3.8-flash-low', 'native_model': 'MODEL_GEMINI_3_8_FLASH',
                'deadline_unix_ms': now + 12000, 'capture_enabled': True, 'body': {'contents': [row], **body}, **flags}

    def run(*requests):
        incoming = io.BytesIO(b''.join(json.dumps(request).encode() + b'\n' for request in requests))
        with (patch.object(sys, 'argv', ['supervisor', '--config', str(config_path)]),
              patch.object(sys, 'stdin', SimpleNamespace(buffer=incoming)),
              patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
              patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output):
            assert supervisor.main() == 0
            events = [call.args[0] for call in output.return_value.emit.call_args_list]
        assert [event['type'] for event in events] == ['supervisor_ready', *['rejected'] * len(requests)]
        for request, event in zip(requests, events[1:], strict=True):
            if request['account_id'] == binding['account_id']:
                assert event['capture_status'] == ('queued' if request['capture_enabled'] else 'disabled')
                assert event['before_send'] is True and event['credential_generation'] == 1
            else:
                assert 'capture_status' not in event and 'before_send' not in event
        return [event['code'] for event in events[1:]]

    setting = {'generationConfig': {'candidateCount': 2}}
    run(submission(1, setting, capture_enabled=False), submission(2, setting, account_id=15),
        submission(3, setting, request_id='synthetic-private-id'))
    assert not path.exists()
    run(*(submission(n, setting) for n in range(4, 24)))
    first = json.loads(path.read_bytes())['recent']
    assert len(first) == 16 and first[0]['request_id'] == str(UUID(int=8))
    assert all(item['field'] == '/body/generationConfig/candidateCount' for item in first)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    schema = {'type': 'object', 'properties': {'synthetic-private-property': {
        'type': 'array', 'items': {'type': 'object', 'properties': {'synthetic-child-field': 7}}}}}
    decl = {'name': 'synthetic_tool', 'parametersJsonSchema': schema, 'description': 'synthetic-description'}
    tool = {'tools': [{'functionDeclarations': [decl]}]}
    safety = [{'category': f'HARM_CATEGORY_{category}', 'threshold': 'BLOCK_MEDIUM_AND_ABOVE'}
              for category in ('HARASSMENT', 'HATE_SPEECH', 'SEXUALLY_EXPLICIT', 'DANGEROUS_CONTENT')]
    codes = run(submission(24, tool), submission(25, {'safetySettings': safety}),
        submission(26, {'contents': [row, row, {'parts': [{'inlineData': {'data': 'synthetic-inline'}}]}]}),
        submission(27, {'toolConfig': {'functionCallingConfig': {'mode': 'UNKNOWN_MODE'}}}),
        # 只剩原厂会丢弃的转义序列和控制字符时，等同空问题。
        submission(28, {'contents': [{'parts': [{'text': '\x1b[2m\x07\t\u200b\r'}]}]}),
        submission(29, {'tools': [{'functionDeclarations': [{'name': 'not a standard tool'}]}]}),
        submission(30, {'systemInstruction': {'parts': [{'synthetic-unknown-key': 'synthetic-unknown-value'}]}}))
    assert codes[0].startswith('invalid_tool_schema:/body/tools/0/functionDeclarations/0/parameters/')
    assert codes[1:5] == ['agy_tui_input_unsupported', 'agy_tui_input_unsupported',
                          'unsupported_gemini_tool_mode', 'agy_tui_input_unsupported']
    assert codes[5] == 'invalid_tool_name'
    raw = path.read_text()
    assert 'synthetic' not in raw and 'BLOCK_MEDIUM_AND_ABOVE' not in raw
    recent = json.loads(raw)['recent']
    assert len(recent) == 16 and recent[0]['request_id'] == str(UUID(int=15))
    assert [(item['code'], item['field']) for item in recent[-7:]] == [
        ('invalid_tool_schema', '/body/tools/0/functionDeclarations/0/parametersJsonSchema'),
        ('agy_tui_input_unsupported', '/body/safetySettings'),
        ('invalid_gemini_media', '/body/contents/2/parts/0/inlineData/mimeType'),
        ('unsupported_gemini_tool_mode', '/body/toolConfig/functionCallingConfig/mode'),
        ('agy_tui_input_unsupported', '/body/contents/0/parts'),
        ('invalid_tool_name', '/body/tools/0/functionDeclarations/0/name'),
        ('unsupported_gemini_field', '/body/systemInstruction/parts/0')]
    with patch.object(supervisor.tui_rejections, 'atomic_json', side_effect=OSError('synthetic write failure')):
        assert run(submission(31, setting)) == ['agy_tui_input_unsupported']
    assert path.read_text() == raw

    history = [row, {**row, 'role': 'model'}, {'role':'user','parts':[{'functionResponse':{
        'name':'synthetic-unknown','response':{}}}]}]
    assert run(submission(32, {'safetySettings': safety, 'contents': history}, disable_safety_filtering=True),
               submission(33, {'safetySettings': None}, disable_safety_filtering=True),
               submission(34, {'safetySettings': [safety[0], safety[0]]}, disable_safety_filtering=True),
               submission(35, {'safetySettings': [{'category': safety[0]['category'], 'threshold': 'synthetic-invalid'}]},
                          disable_safety_filtering=True)) == [
        'agy_tui_input_unsupported', 'invalid_gemini_safety_settings',
        'unsupported_gemini_safety_settings', 'unsupported_gemini_safety_settings']
    assert not (root / 'sessions' / 'safety-policy.json').exists()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
            check=True)

    def test_client_history_is_read_only_scoped_and_complete(self) -> None:
        """覆盖历史角色、旧别名、主问题和跨页完整性。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import sys
import tempfile
from pathlib import Path
sys.path[:0] = sys.argv[1:]
from agy_runtime import tui_history
from agy_runtime.contract import InputError
from runtime_files import atomic_json
source = '早期独有词' + ('史料abc' * 13000) + '近轮独有词'
rows = [{'role':'user','parts':[{'text':source}]},
        {'role':'model','parts':[{'functionCall':{'name':'old','args':{'p':'first'}},'thoughtSignature':'private-opaque'}]},
        {'role':'user','parts':[{'functionResponse':{'name':'legacy-alias','response':{'value':'完成标记'}}}]},
        {'role':'model','parts':[{'text':'此前的最新一句。'}]}]
history = tui_history.client_history(rows)
text = ''.join(history.pages)
assert source in text and '完成标记' in text and 'private-opaque' not in text
assert all(len(page.encode()) <= tui_history.PAGE_BYTES for page in history.pages)
assert history.needs_reader() and history.tool_name([{'name':'read_client_history'}]) != 'read_client_history'
history.reader = history.tool_name([])
prompt = history.prompt('继续', history.reader)
assert '继续' in prompt and '此前的最新一句。' in prompt
assert history.lookup({'page':1})['client_history'] == history.pages[0]
assert history.lookup({'search':'完成标记'})['pages']
assert history.lookup({'page':'../secret'}).get('error')
try:
    history.prompt('超' * 100000, history.reader)
except InputError:
    pass
else:
    raise AssertionError('过长的新问题不应被截断')
# 已有新问题时，旧调用即使缺回填也只作为当时的一条记录。原生等候轮有独立的回执入口。
import json
def record(parts):
    return [json.loads(line) for line in ''.join(tui_history.client_history(parts).pages).splitlines()]
call = {'role': 'model', 'parts': [{'functionCall': {'id': 'old-a', 'name': 'lookup',
        'args': {'meta': {'inlineData': '业务字段'}}}}]}
reply = {'role': 'user', 'parts': [{'functionResponse': {'name': 'lookup', 'id': 'other',
        'response': {'entry': {'inline_data': 23}}, 'scheduling': 'WHEN_IDLE', 'willContinue': False}}]}
for history_rows in ([call], [reply], [call,reply], [call,rows[3],reply], [call,reply,reply]):
    archived = record(history_rows)
    assert [r['source'] for r in archived] == [r['role'] for r in history_rows]
    assert not tui_history.client_history(history_rows).images
    for before, after in zip(history_rows, archived):
        part = before['parts'][0]
        for key in ('functionCall','functionResponse'):
            if key in part:
                assert after['parts'] == [{'record': key, 'value': part[key]}]
moderate = tui_history.client_history([{'role':'user','parts':[{'text':'a' * 16000}]}])
assert moderate.needs_reader() and not moderate.needs_reader('提问', prefer_pages=False)
assert 'a' * 16000 in moderate.prompt('提问', None)
assert not tui_history.client_history([{'parts':[{'text':'@synthetic'}]}]).needs_reader(prefer_pages=False)
assert moderate.needs_reader('问' * 70000, prefer_pages=False)
with tempfile.TemporaryDirectory() as name:
    root = Path(name)
    history.save(root)
    assert tui_history.restore(root, history.digest()).pages == history.pages
    atomic_json(root/'client-history-pages/0.json', {'text':'不同资料'})
    try:
        tui_history.restore(root, history.digest())
    except InputError:
        pass
    else:
        raise AssertionError('已绑定的会话不可取用被替换的资料')
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_import_preserves_native_history_for_streaming_and_json(self) -> None:
        """核对原生历史分段保真。旧适配器仍按原能力选择读页。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import tui_supervisor as supervisor

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 14, 'environment_id': '1' * 32, 'environment_generation': 68}
    config = {**binding, 'source_sha256': supervisor.interactive.SOURCE_SHA, 'memory_mib': 0,
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-binary'), 'max_workers': 1}
    reply = {'session': str(UUID(int=123)), 'text': '合成回答', 'usage': {}}
    dispatched_values = []

    def capture_turn(folder, scoped, image, value, *args):
        dispatched_values.append(dict(value))
        return reply, None, None

    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output'),
          patch.object(supervisor.TuiSupervisor, '_turn', side_effect=capture_turn)):
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
        try:
            def import_history(number, text, streaming):
                now = int(time.time() * 1000)
                request_id = str(UUID(int=number))
                owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': request_id,
                    'credential_snapshot': {'account_id': 14, 'credential_generation': 1,
                        'access_token': 'synthetic-access-marker', 'expires_at': now + 60000,
                        'email': 'synthetic-marker@example.invalid'},
                    'api_token_id': 3, 'model': 'gemini-3.8-flash-low', 'native_model': 'MODEL_GEMINI_3_8_FLASH',
                    'deadline_unix_ms': now + 12000, 'capture_enabled': False, 'tui_projection': streaming,
                    'body': {'contents': [{'role': 'user', 'parts': [{'text': text}]},
                                          {'role': 'user', 'parts': [{'text': '当前问题'}]}]}})
                with owner.condition:
                    assert owner.condition.wait_for(lambda: request_id in owner.finished, timeout=3)
                assert len(dispatched_values) == number
                return dispatched_values[-1]

            complete = '历史开头' + '字' * 80000 + '历史末尾'
            for index, stream in enumerate((True, False), 1):
                dispatched = import_history(index, complete, stream)
                steps, images = dispatched['native_history']
                assert 'client_history' not in dispatched and not images
                assert [role for role, _ in steps] == ['user', 'model', 'user']
                assert steps[1][1] == '' and steps[0][1] + steps[2][1] == complete
                assert all(len(text.encode()) <= supervisor.tui_history.NATIVE_USER_BYTES for _, text in steps)
            with patch.object(supervisor.interactive, 'NATIVE_HISTORY', False):
                legacy = import_history(3, complete, True)['client_history']
                assert legacy.reader == 'read_client_history'
                assert '历史开头' in legacy.pages[0] and '历史末尾' in legacy.pages[-1]
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_ingress_capture_is_independent_of_full_egress(self) -> None:
        """核对入口采集回执、首次建目录及采集故障下的生成收口。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import tui_supervisor as supervisor

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    capture = root / 'flows/api/agy-prepared'
    binding = {'account_id': 14, 'environment_id': '1' * 32, 'environment_generation': 68}
    config = {**binding, 'source_sha256': supervisor.interactive.SOURCE_SHA, 'memory_mib': 0,
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-binary'), 'max_workers': 1, 'capture_root': str(capture)}
    reply = {'session': str(UUID(int=123)), 'text': '合成回答', 'usage': {}}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(supervisor.TuiSupervisor, '_turn', return_value=(reply, None, None))):
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
        try:
            def submit(number, enabled, full_egress, expected):
                now = int(time.time() * 1000)
                request_id = str(UUID(int=number))
                owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': request_id,
                    'credential_snapshot': {'account_id': 14, 'credential_generation': 1,
                        'access_token': 'synthetic-access-marker', 'expires_at': now + 60000,
                        'email': 'synthetic-marker@example.invalid'},
                    'api_token_id': 3, 'model': 'gemini-3.8-flash-low', 'native_model': 'MODEL_GEMINI_3_8_FLASH',
                    'deadline_unix_ms': now + 12000, 'capture_enabled': enabled, 'full_egress': full_egress,
                    'body': {'contents': [{'role': 'user', 'parts': [{'text': '合成请求'}]}]}})
                with owner.condition:
                    assert owner.condition.wait_for(lambda: request_id in owner.finished, timeout=3)
                events = [call.args[0] for call in output.return_value.emit.call_args_list
                          if call.args[0].get('request_id') == request_id]
                assert [event['event']['capture_status'] for event in events
                        if event.get('event', {}).get('type') == 'capture_status'] == [expected]
                assert events[-1]['type'] == 'job_finalized' and events[-1]['status'] == 'completed'

            submit(1, False, False, 'disabled')
            assert not capture.exists()
            submit(2, True, False, 'queued')
            assert capture.is_dir() and capture.stat().st_mode & 0o777 == 0o700
            submit(3, True, True, 'queued')
            capture.rmdir()
            capture.touch()
            submit(4, True, False, 'failed')
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_resume_seed_waits_for_current_process_tools(self) -> None:
        """验证新进程在旧就绪标记清理后独立完成工具发现与实验标志刷新。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive

with TemporaryDirectory() as folder:
    home = Path(folder)
    log_dir = home / '.gemini/antigravity-cli/log'
    log_dir.mkdir(parents=True)
    # 启动前旧日志已有成功标记，新进程不得误读它而提前放行。
    (log_dir / 'cli-old.log').write_bytes(b'I1219 Experiments refreshed after login\n')
    listed = home / 'listed'
    listed.touch()
    old = Mock()
    new = SimpleNamespace(recent=b'', projection=object())
    stages = []
    until = time.monotonic() + 30

    def advance(deadline, cancelled):
        stages.append(len(stages) + 1)
        if len(stages) == 1:
            assert not listed.exists()
            new.recent = interactive.READY
        elif len(stages) == 2:
            listed.touch()
        else:
            (log_dir / 'cli-new.log').write_bytes(b'I1219 Experiments refreshed after login\n')

    new.advance = advance
    actor = SimpleNamespace(terminal=old, home=home, work=home, model='fixture', compact='800K',
                            trust=home / 'trust.pem',
                            caller=SimpleNamespace(folder=home, listed=lambda _: listed.is_file()),
                            _seed_adopted=lambda path: path == log_dir / 'cli-new.log')
    with (patch.object(interactive.tui_native_history, 'seed', return_value=('session', 10)),
          patch.object(interactive, 'Terminal', return_value=new) as terminal,
          patch.object(interactive, '_log_cursor', return_value=(log_dir / 'cli-new.log',))):
        assert interactive.Conversation._resume_seed(actor, None, '', [], until, None) is new
    assert stages == [1, 2, 3] and listed.is_file()
    old.close.assert_called_once()
    # 冷导入换用的二次进程沿用同一账号阈值和受管刷新信任根。
    assert terminal.call_args.args[-2:] == ('800K', home / 'trust.pem')
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_wait_terminal_ready_isolates_old_log_handles_same_second_and_bounds_timeout(self) -> None:
        """验证 _wait_terminal_ready 隔离旧日志、兼容同秒追加、覆盖附件重启，且实验等待超时不误判请求超时。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive

with TemporaryDirectory() as folder:
    home = Path(folder)
    log_dir = home / '.gemini/antigravity-cli/log'
    log_dir.mkdir(parents=True)
    same_log = log_dir / 'cli-20261219_120000.log'
    same_log.write_bytes(b'I1219 Experiments refreshed after login\n')
    known = interactive._log_offsets(home)
    # 1. 同秒日志已有旧标记时不能误命中；只有同文件追加的新字节或新日志才放行。
    assert not interactive._experiments_refreshed(home, known)
    ticks = []
    term = SimpleNamespace(recent=interactive.READY)
    def advance_append(deadline, cancelled):
        ticks.append(deadline)
        with same_log.open('ab') as stream:
            stream.write(b'I1219 Experiments refreshed after login\n')
    term.advance = advance_append
    diag = interactive.AttemptDiagnostics()
    caller = SimpleNamespace(listed=lambda _: True)
    seen_stages = []
    interactive._wait_terminal_ready(home, caller, term, known, time.monotonic() + 30, threading.Event(),
                                     diagnostic=diag, on_stage=seen_stages.append)
    assert len(ticks) == 1
    assert 'experiments_ready_ms' in diag.facts and 'experiments_wait_timeout' not in diag.facts
    assert seen_stages == ['wait_ready', 'mcp_list', 'experiments_ready']

    # 2. 可控单调时钟验证两种截止顺序：
    #    (a) 请求剩余预算 > 8s：8s 实验等待上限先到，记录 experiments_wait_timeout=True 并优雅放行；
    #    (b) 请求剩余预算 < 8s：真实请求截止先到，必须抛出 request_deadline_exceeded 而非放行。
    known2 = interactive._log_offsets(home)
    clock = [100.0]
    def fake_monotonic():
        return clock[0]
    diag2 = interactive.AttemptDiagnostics()
    term2 = SimpleNamespace(recent=interactive.READY)
    def advance_clock_step(deadline, cancelled):
        clock[0] = deadline + 0.01
        raise interactive.InputError('request_deadline_exceeded')
    term2.advance = advance_clock_step
    with patch.object(interactive.time, 'monotonic', side_effect=fake_monotonic), \
            patch.object(interactive, 'EXPERIMENT_REFRESH_WAIT_SECONDS', 8.0):
        interactive._wait_terminal_ready(home, caller, term2, known2, 130.0, threading.Event(), diagnostic=diag2)
    assert diag2.facts.get('experiments_wait_timeout') is True
    assert 'experiments_ready_ms' not in diag2.facts

    clock[0] = 200.0
    diag3 = interactive.AttemptDiagnostics()
    with patch.object(interactive.time, 'monotonic', side_effect=fake_monotonic), \
            patch.object(interactive, 'EXPERIMENT_REFRESH_WAIT_SECONDS', 8.0):
        try:
            interactive._wait_terminal_ready(home, caller, term2, known2, 203.0, threading.Event(), diagnostic=diag3)
            raise AssertionError('expected request_deadline_exceeded when request until < exp_until')
        except interactive.InputError as error:
            assert str(error) == 'request_deadline_exceeded'
    assert 'experiments_wait_timeout' not in diag3.facts

    # 3. 取消信号依然立即抛出 request_cancelled。
    cancel = threading.Event()
    cancel.set()
    try:
        interactive._wait_terminal_ready(home, caller, term2, known2, time.monotonic() + 30, cancel)
        raise AssertionError('expected request_cancelled')
    except interactive.InputError as error:
        assert str(error) == 'request_cancelled'

    # 4. 附件停滞重启路径：旧日志已含刷新标记，重启前重拍偏移快照后必须等待新进程刷新日志才放行。
    restart_home = Path(folder) / 'restart-home'
    restart_log_dir = restart_home / '.gemini/antigravity-cli/log'
    restart_log_dir.mkdir(parents=True)
    (restart_log_dir / 'cli-before.log').write_bytes(b'I1219 Experiments refreshed after login\n')
    restart_listed = restart_home / 'listed'
    restart_listed.touch()
    old_t = SimpleNamespace(close=lambda: None, recent=interactive.READY, projection=SimpleNamespace(_visible_rows=lambda: []),
                            pending=bytearray(), prompt_write_diagnostic=None)
    new_t = SimpleNamespace(close=lambda: None, recent=b'', projection=SimpleNamespace(_visible_rows=lambda: []),
                            pending=bytearray(), prompt_write_diagnostic=None,
                            send=lambda prompt, *, before_write=None, diagnostic=None: before_write())
    restart_steps = []
    def new_t_advance(deadline, cancelled):
        restart_steps.append(len(restart_steps) + 1)
        if len(restart_steps) == 1:
            assert not restart_listed.exists()
            new_t.recent = interactive.READY
        elif len(restart_steps) == 2:
            restart_listed.touch()
        else:
            (restart_log_dir / 'cli-after.log').write_bytes(b'I1219 Experiments refreshed after login\n')
    new_t.advance = new_t_advance
    attach_calls = [0]
    def fake_attach(images, work, terminal, until, cancelled, *, clear_previous=False):
        attach_calls[0] += 1
        if attach_calls[0] == 1:
            raise interactive.tui_history.AttachmentStalled(1, 0)
    restart_actor = interactive.Conversation.__new__(interactive.Conversation)
    restart_actor.home = restart_home
    restart_actor.work = restart_home
    restart_actor.model = 'fixture'
    restart_actor.proxy = ''
    restart_actor.resume = None
    restart_actor.compact = ''
    restart_actor.trust = None
    restart_actor.relay = None
    restart_actor.ready = True
    restart_actor.interrupted_step = None
    restart_actor.prompt = None
    restart_actor.importing = False
    restart_actor.pending_seed = None
    restart_actor.input_image_count = 0
    restart_actor.terminal = old_t
    restart_actor.caller = SimpleNamespace(folder=restart_home, listed=lambda _: restart_listed.is_file())
    diag_r = interactive.AttemptDiagnostics()
    with (patch.object(interactive.tui_history, 'attach_images', side_effect=fake_attach),
          patch.object(interactive, 'Terminal', return_value=new_t),
          patch.object(interactive, '_log_cursor', return_value=None)):
        try:
            restart_actor.ask('img prompt', time.monotonic() + 30, threading.Event(),
                              images=[{'mimeType': 'image/png', 'data': 'AA=='}],
                              diagnostic=diag_r, restart_image=99,
                              before_write=lambda: (_ for _ in ()).throw(RuntimeError('stop_before_send')))
        except RuntimeError as marker:
            assert str(marker) == 'stop_before_send'
    assert attach_calls[0] == 2 and restart_steps == [1, 2, 3]
    assert 'experiments_ready_ms' in diag_r.facts

    # 5. 双版本 adapter.json 身份解析、篡改拒绝以及 1.6.1 --no-server / OSC94 / GRAPHICS 启动参数验证。
    assert interactive._source_identity(Path(interactive.__file__).with_name('adapter.json')) == (
        '1.5.20', 281662176, 'f4fd2a6b777d25a19f08a48c6959908fd1fbb3bd63d918d4937ae8f925e59b48')
    d161 = home / 'adapter-161.json'
    d161.write_text('{"backend":"agy_tui","source_version":"1.6.1"}\n')
    assert interactive._source_identity(d161) == (
        '1.6.1', 369959912, '93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57')
    dbad = home / 'adapter-bad.json'
    dbad.write_text('{"backend":"agy_tui","source_version":"9.9.9"}\n')
    try:
        interactive._source_identity(dbad)
        raise AssertionError('expected ValueError')
    except ValueError:
        pass
    for ver, expect_no_server in (('1.5.20', False), ('1.6.1', True)):
        captured = {}
        def fake_popen(cmd, **kw):
            captured['cmd'] = cmd
            captured['env'] = kw['env']
            return SimpleNamespace(poll=lambda: None)
        t_home = home / f'term-{ver}'
        t_home.mkdir(mode=0o700)
        with (patch.object(interactive, 'SOURCE_VERSION', ver),
              patch.object(interactive, 'TextProjection', return_value=SimpleNamespace()),
              patch.object(interactive.subprocess, 'Popen', side_effect=fake_popen)):
            t = interactive.Terminal(7, t_home, t_home, 'm', '', None)
            import os
            os.close(t.master)
        assert ('--no-server' in captured['cmd']) is expect_no_server
        assert captured['env']['AGY_CLI_OSC94'] == 'off'
        assert captured['env']['AGY_CLI_GRAPHICS'] == 'off'
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_answer_reads_completed_compaction_steps(self) -> None:
        """在完整转录中定位原用户步和最新的已完成压缩。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import json
import sys
import tempfile
from pathlib import Path
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive

session = str(UUID(int=1))
model, prompt = 'gemini-3.8-flash-low', '当前问题'
user = {'step_index': 8, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
        'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n'}
answer = {'step_index': 12, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
          'model': model, 'content': '合成回复'}

def compact(step, status='DONE'):
    return {'step_index': step, 'type': 'CHECKPOINT', 'status': status}

with tempfile.TemporaryDirectory() as folder:
    home = Path(folder)
    path = home / interactive.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    path.parent.mkdir(parents=True)
    for rows, expected in (
        ([user, compact(9, 'RUNNING'), answer], None),
        ([compact(6), compact(4), user, compact(9, 'ERROR'), answer], 6),
        ([compact(6), user, compact(9), answer, compact(13), compact(14, 'RUNNING')], 13),
    ):
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        owner, result, _, user_step, _ = interactive._answer(home, session, 7, prompt, model)
        assert owner == session and user_step == result['user_step'] == 8
        assert result['step'] == 12 and result['text'] == '合成回复'
        assert result.get('checkpoint_step') == expected
        assert ('checkpoint_step' in result) == (expected is not None)
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_reminders_follow_compaction_and_cold_import(self) -> None:
        """核对账号提醒与惰性工具指引的首轮、压缩后补注及冷导入。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt
from agy_runtime import tui_supervisor as supervisor
from agy_runtime.progress_prompt import PROGRESS_INSTRUCTION
from agy_runtime.subagent_prompt import SUBAGENT_INSTRUCTION

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'
policy = {**system_prompt.default_policy(), 'progress_prompt': 'user_reminder', 'subagent_prompt': 'user_reminder'}
short_reminder = f'<system-reminder>\n{PROGRESS_INSTRUCTION}\n\n{SUBAGENT_INSTRUCTION}\n</system-reminder>'
lazy_hint = f'<system-reminder>\n{interactive.LAZY_TOOL_HINT.strip()}\n</system-reminder>'
client_system = '合成客户端系统词'
call = {'id': 'lookup-call', 'name': 'Lookup', 'args': {'key': '合成参数'}}
tools = [{'functionDeclarations': [{'name': call['name'], 'parametersJsonSchema': {'type': 'object'}}]}]
lazy_tools = [{'functionDeclarations': [{'name': 'LazyLookup', 'parametersJsonSchema': {
    'type': 'object', 'description': '字' * 18000}}]}]
tool_model = {'role': 'model', 'parts': [{'text': '合成回复'}, {'functionCall': call}]}
tool_result = {'role': 'user', 'parts': [{'functionResponse': {'name': call['name'], 'id': call['id'],
                                                             'response': {'result': '合成工具结果'}}}]}
sent, events = [], []
tool_waiting = Event()

def row(text, role='user'):
    return {'role': role, 'parts': [{'text': text}]}

def capture(event):
    events.append(event)
    if event.get('event', {}).get('native_tool_pending'):
        tool_waiting.set()

def conversation(image, folder, snapshot, proxy, model, previous, *, native_history=None, tools=None, **options):
    actor = Mock(tools=tools or [], inherit_mcp=bool(tools), compact='')
    actor.alive.return_value = True
    session, worker = previous['session'] if previous else str(uuid4()), str(uuid4())
    step = previous['step'] if previous else len(native_history[0]) - 1 if native_history else -1
    user_step = None

    def reply(text, **fields):
        return {'session': session, 'worker_id': worker, 'step': step, 'user_step': user_step,
                'text': text, 'usage': {}, **fields}

    def ask(prompt, until, cancelled, *, before_write, **options):
        nonlocal step, user_step
        before_write()
        sent.append((prompt, native_history))
        user_step, step = step + 1, step + 2
        if prompt.startswith('首轮压缩\n'):
            step += 1
            return reply('合成回复', checkpoint_step=step - 1)
        if prompt == '调用工具':
            return reply('合成回复', calls=[call])
        answer = reply('合成回复')
        if prompt.startswith('普通首轮\n'):
            del answer['user_step']
        return answer

    def resume_tools(results, until, cancelled, *, on_delivered, **options):
        nonlocal step
        on_delivered()
        step += 3
        return reply('合成续答', checkpoint_step=step - 1)

    actor.ask.side_effect = ask
    actor.resume_tools.side_effect = resume_tools
    return actor

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 14, 'environment_id': '1' * 32, 'environment_generation': 68}
    now = time.time_ns() // 1_000_000
    config = {**binding, 'source_sha256': interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 1}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(interactive, 'Conversation', side_effect=conversation)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(contents, session, *, explicit=False, system_policy=policy, declarations=tools, **fields):
            request = str(uuid4())
            body = {'contents': contents, **({'tools': declarations} if declarations else {})}
            if explicit:
                body['systemInstruction'] = {'parts': [{'text': client_system}]}
            placement = {'user_reminder_index': 0} if explicit else {'use_native_defaults': True}
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': request,
                'client_session': session, 'messages_history': True, 'api_token_id': 3,
                'credential_snapshot': {'account_id': 14, 'credential_generation': 1, 'access_token': 'synthetic-token',
                    'expires_at': now + 60000, 'email': 'synthetic@example.invalid'},
                'model': 'gemini-3.8-flash-low', 'native_model': 'MODEL_GEMINI_3_8_FLASH',
                'deadline_unix_ms': now + 12000, 'body': body,
                'system_prompt_policy': {**system_policy, **placement}, **fields})
            return request

        def checkpoint_path():
            return owner.sessions / next(reversed(owner.idle)) / 'session.json'

        def settle(request):
            with owner.condition:
                assert owner.condition.wait_for(lambda: request in owner.finished, timeout=3)
                receipts = [item for item in events if item['request_id'] == request]
                assert receipts[-1].get('status') == 'completed', receipts
                return supervisor.read_private(checkpoint_path())

        def advance(session, prefix, text, injected, *, reminder=short_reminder, **fields):
            contents = [*prefix, row(text)]
            state = settle(submit(contents, session, **fields))
            assert sent[-1] == (text + ('\n\n' + reminder if injected else ''), None), sent[-1]
            return [*contents, row('合成回复', 'model')], state

        try:
            steady = 'a' * 64
            prefix, state = advance(steady, [], '普通首轮', True)
            assert state['reminder_step'] == state['step'] == 1
            _, state = advance(steady, prefix, '普通次轮', False)
            assert state['reminder_step'] == 1 and 'checkpoint_step' not in state

            hot = 'b' * 64
            prefix, state = advance(hot, [], '首轮压缩', True)
            assert (state['reminder_step'], state['checkpoint_step'], state['step']) == (0, 1, 2)
            prefix, state = advance(hot, prefix, '压缩后新问题', True)
            assert (state['reminder_step'], state['checkpoint_step']) == (3, 1)
            prefix, state = advance(hot, prefix, '压缩后继续', False)
            assert state['reminder_step'] == 3

            pending = [*prefix, row('调用工具')]
            waiting = submit(pending, hot)
            assert tool_waiting.wait(3)
            receipt = [*pending, tool_model, tool_result]
            owner.finish_tools({'request_id': str(uuid4()), 'previous_request_id': waiting, 'api_token_id': 3,
                                'body': {'contents': receipt}}, Event())
            prompt_count = len(sent)
            backfill = submit(receipt, hot, previous_tool_attempt=waiting, previous_tool_revision=owner.revision)
            state = settle(backfill)
            assert len(sent) == prompt_count and state['reminder_step'] == 3 and state['checkpoint_step'] > 3
            prefix, state = advance(hot, [*receipt, row('合成续答', 'model')], '回填压缩后新问题', True)
            assert state['reminder_step'] > state['checkpoint_step']
            prefix, state = advance(hot, prefix, '回填压缩后继续', False)

            # 旧档案已有压缩坐标时，用下一次注入补齐提醒坐标。
            del state['reminder_step']
            supervisor.atomic_json(checkpoint_path(), state)
            prefix, _ = advance(hot, prefix, '旧档案接续', True)
            advance(hot, prefix, '旧档案再次接续', False)

            for explicit in (False, True):
                for cold_receipt in (False, True):
                    if cold_receipt:
                        contents = [row('旧问题'), tool_model, tool_result]
                        text, archived = '根据本轮已提供的工具结果继续完成原任务。', '合成工具结果'
                    else:
                        text, archived = '当前问题', '旧回答'
                        contents = [row('旧问题'), row(archived, 'model'), row(text)]
                    state = settle(submit(contents, uuid4().hex * 2, explicit=explicit, tui_history_fork=cold_receipt))
                    prompt, (steps, images) = sent[-1]
                    full_reminder = short_reminder.replace('<system-reminder>\n', f'<system-reminder>\n{client_system}\n\n')
                    assert prompt == (text if explicit else text + '\n\n' + short_reminder)
                    assert steps[0] == ('user', '旧问题' + ('\n\n' + full_reminder if explicit else ''))
                    assert sum(text.count('<system-reminder>') for _, text in steps) == int(explicit)
                    assert not images and archived in steps[-1][1]
                    assert state['reminder_step'] == state['step'] - 1 and 'checkpoint_step' not in state

            # 忽略客户端系统词时，指引随当前轮投递并独立记录位置。
            native = {'system_policy': system_prompt.default_policy(), 'declarations': lazy_tools}
            lazy = 'c' * 64
            prefix, state = advance(lazy, [], '首轮压缩', True, reminder=lazy_hint, **native)
            assert state['structured_history'] and (state['lazy_hint_step'], state['checkpoint_step']) == (0, 1)
            assert state['agent_system_sha256'] is None and state['reminder_sha256'] is None
            prefix, state = advance(lazy, prefix, '压缩后新问题', True, reminder=lazy_hint, **native)
            assert (state['lazy_hint_step'], state['checkpoint_step']) == (3, 1)
            prefix, state = advance(lazy, prefix, '压缩后继续', False, **native)
            assert state['lazy_hint_step'] == 3

            state = settle(submit([*prefix, row('冷导入新问题')], 'd' * 64, **native))
            prompt, (steps, _) = sent[-1]
            assert prompt == '冷导入新问题\n\n' + lazy_hint
            assert all(lazy_hint not in text for _, text in steps)
            assert state['lazy_hint_step'] == state['step'] - 1
            _, state = advance('e' * 64, [], '仅预加载工具', False, system_policy=native['system_policy'])
            assert 'lazy_hint_step' not in state

            # 携带 client_cwd 的会话（含无工具编码问答）：首轮注入、热续轮不重注、远程压缩与目录变化各补注一次；无目录声明的纯聊天不污染。
            cwd_one = '/root/project/xhgj-ai-workorders'
            cwd_two = '/root/project/vibecoding-bench'
            cwd_hint_one = f'<system-reminder>\n{interactive.client_cwd_hint(cwd_one)}\n</system-reminder>'
            cwd_hint_two = f'<system-reminder>\n{interactive.client_cwd_hint(cwd_two)}\n</system-reminder>'
            cwd_scope = 'f' * 64
            prefix, state = advance(cwd_scope, [], '首轮压缩', True, reminder=cwd_hint_one,
                                    system_policy=native['system_policy'], client_cwd=cwd_one)
            assert (state['cwd_hint_step'], state['cwd_hint_cwd'], state['checkpoint_step']) == (0, cwd_one, 1)
            prefix, state = advance(cwd_scope, prefix, '压缩后新问题', True, reminder=cwd_hint_one,
                                    system_policy=native['system_policy'], client_cwd=cwd_one)
            assert (state['cwd_hint_step'], state['cwd_hint_cwd']) == (3, cwd_one)
            prefix, state = advance(cwd_scope, prefix, '热续不重注', False,
                                    system_policy=native['system_policy'], client_cwd=cwd_one)
            assert (state['cwd_hint_step'], state['cwd_hint_cwd']) == (3, cwd_one)
            prefix, state = advance(cwd_scope, prefix, '切换工作目录', True, reminder=cwd_hint_two,
                                    system_policy=native['system_policy'], client_cwd=cwd_two)
            assert state['cwd_hint_cwd'] == cwd_two and state['cwd_hint_step'] > 3
            _, state_no_tools_cwd = advance('1' * 64, [], '无工具编码问答也纠偏目录', True, reminder=cwd_hint_one,
                                            system_policy=native['system_policy'], declarations=[], client_cwd=cwd_one)
            assert state_no_tools_cwd['cwd_hint_cwd'] == cwd_one and type(state_no_tools_cwd['cwd_hint_step']) is int
            _, state_plain_chat = advance('6' * 64, [], '无目录声明纯聊天不污染', False,
                                          system_policy=native['system_policy'], declarations=[])
            assert 'cwd_hint_step' not in state_plain_chat and 'cwd_hint_cwd' not in state_plain_chat

            # 旧检查点缺少 cwd_hint_step 时，下一轮自动补注并落盘；非法 client_cwd 静默降级不报错。
            legacy_cwd_scope = '2' * 64
            legacy_prefix, legacy_state = advance(legacy_cwd_scope, [], '旧检查点首轮', False,
                                                  system_policy=native['system_policy'], client_cwd='/bad\npath')
            assert 'cwd_hint_step' not in legacy_state
            supervisor.atomic_json(checkpoint_path(), {**legacy_state, 'structured_history': True})
            legacy_prefix, legacy_state = advance(legacy_cwd_scope, legacy_prefix, '旧检查点补注', True,
                                                  reminder=cwd_hint_one, system_policy=native['system_policy'],
                                                  client_cwd=cwd_one)
            assert legacy_state['cwd_hint_cwd'] == cwd_one and type(legacy_state['cwd_hint_step']) is int

            # 191,900 字节合法长正文遇可选 CWD 提示超 192KB 原厂上限时静默跳过，保全用户输入不返回 400。
            long_text = 'a' * 191900
            _, long_state = advance('3' * 64, [], long_text, False,
                                    system_policy=native['system_policy'], client_cwd=cwd_one)
            assert 'cwd_hint_step' not in long_state and 'cwd_hint_cwd' not in long_state

            # 冷导入含 1 张历史图片 + 贴近 192KB 边界正文，初判刚好卡在 192KB 内，但追加历史附件说明后超限；
            # 监督器须在 native_history 确定历史图片数后撤回 CWD 提示，确保最终送入 Conversation.ask <= 192KB。
            import base64, struct, zlib
            def _png_chunk(tag, payload):
                return struct.pack('>I', len(payload)) + tag + payload + struct.pack('>I', zlib.crc32(tag + payload) & 0xffffffff)
            tiny_png = base64.b64encode(
                b'\x89PNG\r\n\x1a\n'
                + _png_chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
                + _png_chunk(b'IDAT', zlib.compress(b'\x00\x00\x00\x00'))
                + _png_chunk(b'IEND', b'')
            ).decode()
            cwd_hint_a = f'<system-reminder>\n{interactive.client_cwd_hint("/project/A")}\n</system-reminder>'
            boundary_len = 192000 - len(f'<USER_REQUEST>\n\n\n{cwd_hint_a}\n</USER_REQUEST>\n'.encode()) - 10
            boundary_text = 'a' * boundary_len
            img_history = [
                {'role': 'user', 'parts': [{'text': '看图'}, {'inlineData': {'mimeType': 'image/png', 'data': tiny_png}}]},
                row('收到', 'model'),
                row(boundary_text),
            ]
            img_state = settle(submit(img_history, '5' * 64, system_policy=native['system_policy'], client_cwd='/project/A'))
            img_prompt, (_, hist_imgs) = sent[-1]
            assert len(hist_imgs) == 1
            assert img_prompt == boundary_text
            img_note = f'\n\n附件按顺序排列，前 {len(hist_imgs)} 张是旧对话中编号的图片。'
            assert len(('<USER_REQUEST>\n' + interactive.editor_prompt(img_prompt) + img_note + '\n</USER_REQUEST>\n').encode()) <= 192000
            assert 'cwd_hint_step' not in img_state and 'cwd_hint_cwd' not in img_state

            # 停放工具回填允许省略 tools，监督器从 parked_tool 恢复工具声明后按新目录注入纠偏（冷导入路径）。
            parked_scope = '4' * 64
            parked_seed = [row('停放前问题')]
            parked_req = submit(parked_seed, parked_scope, system_policy=native['system_policy'], client_cwd=cwd_one)
            parked_state = settle(parked_req)
            assert parked_state['cwd_hint_cwd'] == cwd_one
            parked_path = checkpoint_path()
            with owner.condition:
                owner.idle.pop(parked_path.parent.name, None)
            parked_doc = supervisor.read_private(parked_path)
            parked_doc.update(
                phase='empty',
                parked_tool={
                    'expires_at_ms': now + 60000,
                    'credential_generation': 1,
                    'tool_definitions': interactive.tool_definitions({'tools': tools}),
                    'prefix_count': 1,
                    'prefix_key': supervisor._history_key(parked_seed),
                    'calls': [call],
                    'model_key': supervisor._history_key([tool_model]),
                },
            )
            supervisor.atomic_json(parked_path, parked_doc)
            parked_receipt = [*parked_seed, tool_model, tool_result]
            resumed = settle(submit(parked_receipt, parked_scope, system_policy=native['system_policy'],
                                    declarations=[], client_cwd=cwd_two))
            resumed_prompt, _ = sent[-1]
            assert cwd_hint_two in resumed_prompt and resumed['cwd_hint_cwd'] == cwd_two
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_mid_tool_loop_compaction_reinjects_once_via_tool_reply(self) -> None:
        """核对工具循环中途触发远程压缩时经下一笔 MCP 回包补注一次、不重复注且非空系统词不重注惰性指引。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
import json
import os
from pathlib import Path
from select import select
import sqlite3
from subprocess import PIPE, Popen
import sys
import tempfile
from threading import Event
import time
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt
from agy_runtime import tui_supervisor as supervisor
from agy_runtime.progress_prompt import PROGRESS_INSTRUCTION
from agy_runtime.subagent_prompt import SUBAGENT_INSTRUCTION
from agy_runtime.tui_caller_stdio import __file__ as stdio_script
from agy_runtime.tui_caller_tools import CallerTools, MCP_PREFIX

# 1. 核对 CallerTools.deliver() 对 system_reminder（单用及与 user_followup 同用）的前插交付格式。
def field(tag, value):
    size = len(value)
    length = bytearray()
    while size >= 128:
        length.append(size & 127 | 128)
        size >>= 7
    return tag + length + bytes([size]) + value

def raw_call(identity, name, arguments):
    return (field(b'\x0a', identity.encode()) + field(b'\x12', name.encode())
            + field(b'\x1a', json.dumps(arguments, ensure_ascii=False).encode()))

with tempfile.TemporaryDirectory() as box:
    home = Path(box)
    caller = CallerTools(home, [{'name': 'Read', 'description': '读文件',
        'inputSchema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}}])
    try:
        session, trajectory = str(uuid4()), str(uuid4())
        database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
        database.parent.mkdir(parents=True)
        full_name = MCP_PREFIX + 'Read'
        c1 = raw_call('rem-1', full_name, {'file_path': '/1'})
        c2 = raw_call('rem-2', full_name, {'file_path': '/2'})
        with closing(sqlite3.connect(database)) as db:
            db.executescript('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_format INTEGER,'
                'status INTEGER, metadata BLOB, step_payload BLOB); CREATE TABLE trajectory_meta(cascade_id TEXT, trajectory_id TEXT);')
            db.execute('INSERT INTO trajectory_meta VALUES (?, ?)', (session, trajectory))
            db.execute('INSERT INTO steps VALUES (0, 15, 0, 3, NULL, ?)',
                       (field(b'\xa2\x01', field(b'\x3a', c1) + field(b'\x3a', c2)),))
            db.execute('INSERT INTO steps VALUES (2, 132, 0, 3, ?, NULL)', (field(b'\x22', c1),))
            db.execute('INSERT INTO steps VALUES (4, 132, 0, 3, ?, NULL)', (field(b'\x22', c2),))
            db.commit()
        with Popen([sys.executable, '-I', '-B', stdio_script, str(caller.folder)], stdin=PIPE, stdout=PIPE) as process:
            try:
                for req_id, path_arg, step_no in ((1, '/1', 2), (2, '/2', 4)):
                    packet = {'jsonrpc': '2.0', 'id': req_id, 'method': 'tools/call', 'params': {
                        'name': 'Read', 'arguments': {'file_path': path_arg},
                        '_meta': {'antigravity.google/conversation_id': session,
                                  'antigravity.google/root_conversation_id': session,
                                  'progressToken': f'{trajectory}:{step_no}'}}}
                    process.stdin.write((json.dumps(packet) + '\n').encode())
                process.stdin.flush()
                until = time.monotonic() + 3
                while len(list(caller.folder.glob('call-*'))) < 2:
                    assert time.monotonic() < until
                    time.sleep(.01)
                observed = caller.observe(home, {'session': session, 'step': 0, 'native_calls': [
                    {'name': full_name, 'args': {'file_path': '/1'}},
                    {'name': full_name, 'args': {'file_path': '/2'}}]})
                assert observed == [
                    {'id': 'rem-1', 'name': 'Read', 'args': {'file_path': '/1'}},
                    {'id': 'rem-2', 'name': 'Read', 'args': {'file_path': '/2'}},
                ]
                caller.accept([
                    {'id': 'rem-1', 'name': 'Read', 'response': {'content': '结果一'}, 'system_reminder': '<system-reminder>\n提醒一\n</system-reminder>'},
                    {'id': 'rem-2', 'name': 'Read', 'response': {'content': '结果二'},
                     'system_reminder': '<system-reminder>\n紧凑提示\n</system-reminder>',
                     'tool_reminder': '<system-reminder>\n长规则二\n</system-reminder>',
                     'user_followup': '追加问题'},
                ])
                while not caller.deliver():
                    assert time.monotonic() < until
                    time.sleep(.01)
                assert select([process.stdout], [], [], 2)[0]
                replies = {item['id']: item['result'] for item in (json.loads(process.stdout.readline()) for _ in range(2))}
                assert replies[1] == {'content': [
                    {'type': 'text', 'text': '<system-reminder>\n提醒一\n</system-reminder>'},
                    {'type': 'text', 'text': '结果一'},
                ], 'isError': False}
                assert replies[2] == {'content': [
                    {'type': 'text', 'text': '<system-reminder>\n紧凑提示\n</system-reminder>'},
                    {'type': 'text', 'text': '[工具结果之后的用户消息]\n追加问题'},
                    {'type': 'text', 'text': '<system-reminder>\n长规则二\n</system-reminder>'},
                    {'type': 'text', 'text': '结果二'},
                ], 'isError': False}
            finally:
                process.terminate()
    finally:
        caller.close()

# 2. 核对 TuiSupervisor 工具循环中途发生一次或两次远程压缩时的补注、不重复注及非空系统词边界。
system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'
policy = {**system_prompt.default_policy(), 'progress_prompt': 'user_reminder', 'subagent_prompt': 'user_reminder'}
short_reminder = f'<system-reminder>\n{PROGRESS_INSTRUCTION}\n\n{SUBAGENT_INSTRUCTION}\n</system-reminder>'
lazy_hint = f'<system-reminder>\n{interactive.LAZY_TOOL_HINT.strip()}\n</system-reminder>'
lazy_tools = [{'functionDeclarations': [
    {'name': 'Lookup', 'parametersJsonSchema': {'type': 'object'}},
    {'name': 'LazyLookup', 'parametersJsonSchema': {'type': 'object', 'description': '字' * 18000}},
]}]
sent_prompts, delivered_batches, events = [], [], []
tool_waiting = Event()

def row(text, role='user'):
    return {'role': role, 'parts': [{'text': text}]}

def capture(event):
    events.append(event)
    if event.get('event', {}).get('native_tool_pending'):
        tool_waiting.set()

def make_call(n):
    return {'id': f'call-{n}', 'name': 'Lookup', 'args': {'n': n}}

def conversation(image, folder, snapshot, proxy, model, previous, *, native_history=None, tools=None, **options):
    actor = Mock(tools=tools or [], inherit_mcp=bool(tools), compact='')
    actor.alive.return_value = True
    session, worker = previous['session'] if previous else str(uuid4()), str(uuid4())
    step = previous['step'] if previous else -1
    user_step = None
    checkpoint_step = None
    call_seq = 0
    resume_count = 0

    def reply(text, **fields):
        extra = {'checkpoint_step': checkpoint_step} if checkpoint_step is not None else {}
        return {'session': session, 'worker_id': worker, 'step': step, 'user_step': user_step,
                'text': text, 'usage': {}, **extra, **fields}

    def ask(prompt, until, cancelled, *, before_write, **options):
        nonlocal step, user_step, call_seq, resume_count
        before_write()
        sent_prompts.append(prompt)
        user_step, step = step + 1, step + 2
        resume_count = 0
        if prompt.startswith('长工具链'):
            call_seq += 1
            return reply('首步工具', calls=[make_call(call_seq)])
        return reply('直接回复')

    def resume_tools(results, until, cancelled, *, on_delivered, **options):
        nonlocal step, checkpoint_step, call_seq, resume_count
        delivered_batches.append([dict(item) for item in results])
        on_delivered()
        resume_count += 1
        step += 2
        if resume_count == 1:
            # 第一次工具回填后触发原厂远程压缩，随后模型继续调第 2 个工具。
            checkpoint_step = step - 1
            call_seq += 1
            return reply('压缩后第二步工具', calls=[make_call(call_seq)])
        if resume_count == 2:
            # 第二次工具回填后不再压缩，继续调第 3 个工具，验证不会重复补注。
            call_seq += 1
            return reply('第三步工具', calls=[make_call(call_seq)])
        if resume_count == 3:
            # 第三次工具回填后触发第二次远程压缩，继续调第 4 个工具，验证会再次补注一次。
            checkpoint_step = step - 1
            call_seq += 1
            return reply('二次压缩后第四步工具', calls=[make_call(call_seq)])
        return reply('工具链结束')

    actor.ask.side_effect = ask
    actor.resume_tools.side_effect = resume_tools
    return actor

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 14, 'environment_id': '1' * 32, 'environment_generation': 68}
    now = time.time_ns() // 1_000_000
    config = {**binding, 'source_sha256': interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 2}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(interactive, 'Conversation', side_effect=conversation)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(contents, scope, *, system_policy=policy, client_system=None, use_native_defaults=True, **extra):
            request_id = str(uuid4())
            body = {'contents': contents, 'tools': lazy_tools}
            if client_system is not None:
                body['systemInstruction'] = {'parts': [{'text': client_system}]}
            placement = {'use_native_defaults': True} if use_native_defaults else {}
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': request_id,
                          'client_session': scope, 'messages_history': True, 'api_token_id': 3,
                          'credential_snapshot': {'account_id': 14, 'credential_generation': 1,
                              'access_token': 'synthetic-token', 'expires_at': now + 60000,
                              'email': 'synthetic@example.invalid'},
                          'model': 'gemini-3.8-flash-low', 'native_model': 'MODEL_GEMINI_3_8_FLASH',
                          'deadline_unix_ms': now + 12000, 'body': body,
                          'system_prompt_policy': {**system_policy, **placement}, **extra})
            return request_id

        def settle(request_id):
            with owner.condition:
                assert owner.condition.wait_for(lambda: request_id in owner.finished, timeout=5)
                receipts = [item for item in events if item.get('request_id') == request_id]
                assert receipts[-1].get('status') == 'completed', receipts
                return supervisor.read_private(owner.sessions / next(reversed(owner.idle)) / 'session.json')

        def run_tool_chain(scope, *, system_policy=policy, client_system=None, use_native_defaults=True,
                           initial_cwd=None, backfill_cwds=None):
            delivered_batches.clear()
            contents = [row('长工具链')]
            tool_waiting.clear()
            initial_extra = {'client_cwd': initial_cwd} if initial_cwd is not None else {}
            waiting = submit(contents, scope, system_policy=system_policy, client_system=client_system,
                             use_native_defaults=use_native_defaults, **initial_extra)
            texts = ('首步工具', '压缩后第二步工具', '第三步工具', '二次压缩后第四步工具')
            for idx in range(1, 5):
                assert tool_waiting.wait(5), f'第 {idx} 步工具未进入等待'
                tool_waiting.clear()
                call = make_call(idx)
                contents = [*contents,
                            {'role': 'model', 'parts': [{'text': texts[idx - 1]}, {'functionCall': call}]},
                            {'role': 'user', 'parts': [{'functionResponse': {'name': call['name'], 'id': call['id'],
                                                                             'response': {'result': f'r{idx}'}}}]}]
                owner.finish_tools({'request_id': str(uuid4()), 'previous_request_id': waiting, 'api_token_id': 3,
                                    'body': {'contents': contents, 'tools': lazy_tools}}, Event())
                step_cwd = backfill_cwds[idx - 1] if backfill_cwds else None
                step_extra = {'client_cwd': step_cwd} if step_cwd is not None else {}
                waiting = submit(contents, scope, system_policy=system_policy, client_system=client_system,
                                 use_native_defaults=use_native_defaults,
                                 previous_tool_attempt=waiting, previous_tool_revision=owner.revision,
                                 **step_extra)
            state = settle(waiting)
            return [*contents, row('工具链结束', 'model')], state

        try:
            # 场景 A：空 Agent 系统词（use_native_defaults）+ 进度/子代理提醒 + 惰性工具。
            scope_a = 'a' * 64
            prefix, state = run_tool_chain(scope_a)
            # 每次完成的压缩只在首次观测它的回填轮报告，后续帧中的旧步号不能重复计入。
            compactions = [item.get('tui_diagnostic', {}).get('checkpoint_step')
                           for item in events if item['type'] == 'job_finalized']
            assert compactions == [None, 2, None, 6, None], compactions
            assert len(delivered_batches) == 4
            assert 'system_reminder' not in delivered_batches[0][-1] and 'tool_reminder' not in delivered_batches[0][-1]
            assert delivered_batches[1][-1]['system_reminder'] == lazy_hint
            assert delivered_batches[1][-1]['tool_reminder'] == short_reminder
            assert 'system_reminder' not in delivered_batches[2][-1] and 'tool_reminder' not in delivered_batches[2][-1]
            assert delivered_batches[3][-1]['system_reminder'] == lazy_hint
            assert delivered_batches[3][-1]['tool_reminder'] == short_reminder
            assert state['reminder_step'] > state['checkpoint_step']
            assert state['lazy_hint_step'] > state['checkpoint_step']
            # 下一条新用户消息不应重复补注。
            before = len(sent_prompts)
            req = submit([*prefix, row('压缩后常规追问')], scope_a)
            settle(req)
            assert len(sent_prompts) == before + 1 and sent_prompts[-1] == '压缩后常规追问'

            # 场景 B：保留客户端系统词（非空 Agent 正文）时，惰性指引已在系统词中，工具回包只补注账号提醒。
            scope_b = 'b' * 64
            _, state_b = run_tool_chain(scope_b, client_system='保留的客户端系统词', use_native_defaults=False)
            assert len(delivered_batches) == 4
            assert 'system_reminder' not in delivered_batches[0][-1] and 'tool_reminder' not in delivered_batches[0][-1]
            assert 'system_reminder' not in delivered_batches[1][-1]
            assert delivered_batches[1][-1]['tool_reminder'] == short_reminder
            assert 'system_reminder' not in delivered_batches[2][-1] and 'tool_reminder' not in delivered_batches[2][-1]
            assert 'system_reminder' not in delivered_batches[3][-1]
            assert delivered_batches[3][-1]['tool_reminder'] == short_reminder
            assert state_b['reminder_step'] > state_b['checkpoint_step']
            assert 'lazy_hint_step' not in state_b

            # 场景 C：热工具循环中回填更换目录 /project/A -> /project/B，立刻补注新目录且后续两次压缩均补注 /project/B。
            cwd_a, cwd_b = '/project/A', '/project/B'
            cwd_hint_b = f'<system-reminder>\n{interactive.client_cwd_hint(cwd_b)}\n</system-reminder>'
            scope_c = 'c' * 64
            prefix_c, state_c = run_tool_chain(scope_c, initial_cwd=cwd_a, backfill_cwds=[cwd_b, None, None, None])
            assert len(delivered_batches) == 4
            assert delivered_batches[0][-1]['system_reminder'] == cwd_hint_b
            assert 'tool_reminder' not in delivered_batches[0][-1]
            assert delivered_batches[1][-1]['system_reminder'] == cwd_hint_b + '\n\n' + lazy_hint
            assert delivered_batches[1][-1]['tool_reminder'] == short_reminder
            assert 'system_reminder' not in delivered_batches[2][-1] and 'tool_reminder' not in delivered_batches[2][-1]
            assert delivered_batches[3][-1]['system_reminder'] == cwd_hint_b + '\n\n' + lazy_hint
            assert delivered_batches[3][-1]['tool_reminder'] == short_reminder
            assert state_c['cwd_hint_cwd'] == cwd_b and state_c['cwd_hint_step'] > state_c['checkpoint_step']
            before_c = len(sent_prompts)
            settle(submit([*prefix_c, row('同目录追问')], scope_c, client_cwd=cwd_b))
            assert len(sent_prompts) == before_c + 1 and sent_prompts[-1] == '同目录追问'
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_auto_compact_override_starts_process_and_restarts_idle_session(self) -> None:
        """阈值写入原厂进程环境；改值后下一轮换进程接续，待回填工具批次仍由原进程完成。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import auto_compact, interactive
from agy_runtime import tui_supervisor as supervisor
from agy_runtime.contract import InputError

for value in ('700000', '800K', '0.5M', '1%', '90%', '100%'):
    assert auto_compact.normalize(value) == value
assert auto_compact.normalize(None) == ''
for value in ('', '0', '120%', '0%', 'abc', '800k', '0K', '0.0M', ' 80%', '123456789', 800000):
    try:
        auto_compact.normalize(value)
    except InputError as error:
        assert str(error) == 'invalid_auto_compact_override'
    else:
        raise AssertionError(f'接受了无效阈值：{value!r}')

# 真实 PTY 启动参数：有值才写入原厂进程环境。
with tempfile.TemporaryDirectory() as folder:
    home = Path(folder)
    for compact in ('800K', ''):
        with patch.object(interactive.subprocess, 'Popen') as popen, patch.object(interactive, 'TextProjection'):
            interactive.Terminal(0, home, folder, 'fixture', '', None, compact)
        environment = popen.call_args.kwargs['env']
        assert environment.get('AGY_CLI_AUTO_COMPACT_OVERRIDE') == (compact or None), environment
        assert 'SSL_CERT_FILE' not in environment
    # 受管刷新只追加刷新端点的信任根，代理改指监督器的本机端口。
    with patch.object(interactive.subprocess, 'Popen') as popen, patch.object(interactive, 'TextProjection'):
        interactive.Terminal(0, home, folder, 'fixture', 'http://127.0.0.1:1', None, '', home / 'trust.pem')
    environment = popen.call_args.kwargs['env']
    assert environment['SSL_CERT_FILE'] == str(home / 'trust.pem') and environment['HTTPS_PROXY'] == 'http://127.0.0.1:1'

events, actors, delivered = [], [], []
tool_waiting = Event()

def capture(event):
    events.append(event)
    if event.get('event', {}).get('native_tool_pending'):
        tool_waiting.set()

class Actor(supervisor.interactive.Conversation):
    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, system='', compact='',
                 relay=None):
        self.relay = relay
        self.tools = tools or []
        self.previous = previous
        self.model = model
        self.compact = compact
        self.inherit_mcp = previous.get('inherit_mcp') if previous else bool(self.tools)
        self.closed = False
        self.caller = None
        self.history = None
        self.terminal = SimpleNamespace(process=Mock(), close=Mock())
        self.terminal.process.poll.return_value = None
        actors.append(self)

    def close(self):
        self.closed = True
        self.terminal.process.poll.return_value = 1

    def ask(self, prompt, until, cancelled, *, before_write, **options):
        before_write()
        options['diagnostic'].observe('prompt_written_ms')
        # 原生 --resume 沿用原会话，步骤继续增长。
        session = self.previous['session'] if self.previous else str(UUID(int=7))
        step = self.previous['step'] + 2 if self.previous else 1
        answer = {'session': session, 'worker_id': str(UUID(int=99)), 'step': step, 'text': '合成回复', 'usage': {}}
        if prompt == '普通工具等待':
            answer['calls'] = [{'id': 'bash-call', 'name': 'Bash', 'args': {'command': 'printf synthetic'}}]
        return answer

    def resume_tools(self, results, until, cancelled, *, on_delivered, **options):
        delivered.append(self)
        on_delivered()
        options['diagnostic'].observe('native_model_step_ms')
        return {'session': self.previous['session'] if self.previous else str(UUID(int=7)),
                'worker_id': str(UUID(int=99)), 'step': 9, 'text': '工具完成', 'usage': {}}

def row(text, role='user'):
    return {'role': role, 'parts': [{'text': text}]}

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 14, 'environment_id': '1' * 32, 'environment_generation': 68}
    now = int(time.time() * 1000)
    config = {**binding, 'source_sha256': supervisor.interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 2}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(supervisor.interactive, 'Conversation', Actor),
          patch.object(supervisor.interactive, 'verify_history'),
          patch.object(supervisor.interactive, 'NATIVE_HISTORY', False)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(number, contents, compact=None, session='a' * 64, tools=None, **handoff):
            request = str(UUID(int=number))
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': request,
                'client_session': session, 'credential_snapshot': {'account_id': 14, 'credential_generation': 1,
                    'access_token': 'synthetic-token', 'expires_at': now + 60000, 'email': 'agent@example.invalid'},
                'api_token_id': 3, 'model': 'gemini-3.8-flash-low', 'native_model': 'MODEL_GEMINI_3_8_FLASH',
                'deadline_unix_ms': now + 20000, 'capture_enabled': False,
                'body': {'contents': contents, **({'tools': tools} if tools else {})},
                **({'auto_compact_override': compact} if compact is not None else {}), **handoff})
            return request

        def settle(request):
            with owner.condition:
                assert owner.condition.wait_for(lambda: request in owner.finished, timeout=3)
            finalized = [item for item in events if item.get('request_id') == request and 'status' in item]
            assert finalized[-1]['status'] == 'completed', finalized
            return finalized[-1]['tui_diagnostic']

        try:
            history = [row('第一轮')]
            assert settle(submit(1, history))['auto_compact_override'] == ''
            assert len(actors) == 1 and actors[0].compact == ''
            history += [row('合成回复', 'model'), row('第二轮')]
            diagnostic = settle(submit(2, history, '800K'))
            # 改值后关闭旧进程，新进程沿 --resume 接续原会话。
            assert diagnostic['auto_compact_override'] == '800K' and diagnostic['compact_restart'] is True
            assert len(actors) == 2 and actors[0].closed and actors[1].compact == '800K'
            assert actors[1].previous['session'] == str(UUID(int=7))
            history += [row('合成回复', 'model'), row('第三轮')]
            diagnostic = settle(submit(3, history, '800K'))
            assert diagnostic['auto_compact_override'] == '800K' and 'compact_restart' not in diagnostic
            assert len(actors) == 2

            bash = {'id': 'bash-call', 'name': 'Bash', 'args': {'command': 'printf synthetic'}}
            tools = [{'functionDeclarations': [{'name': 'Bash', 'parametersJsonSchema': {'type': 'object'}}]}]
            tool_input = [row('普通工具等待')]
            tool_history = [*tool_input, {'role': 'model', 'parts': [{'text': '合成回复'}, {'functionCall': bash}]},
                            {'role': 'user', 'parts': [{'functionResponse': {'id': bash['id'], 'name': bash['name'],
                                                                 'response': {'result': '合成工具回执'}}}]}]
            waiting = submit(4, tool_input, '800K', session='b' * 64, tools=tools, messages_history=True)
            assert tool_waiting.wait(3)
            tool_actor = actors[-1]
            assert tool_actor.compact == '800K'
            # 工具等待期间改值：原批次仍交给原进程，回填不能因阈值变化拒绝。
            owner.finish_tools({'request_id': str(UUID(int=40)), 'previous_request_id': waiting, 'api_token_id': 3,
                                'body': {'contents': tool_history}}, Event())
            backfill = submit(5, tool_history, '90%', session='b' * 64, tools=tools, messages_history=True,
                              previous_tool_attempt=waiting, previous_tool_revision=owner.revision)
            diagnostic = settle(backfill)
            assert delivered == [tool_actor] and diagnostic['auto_compact_override'] == '800K'
            assert 'compact_restart' not in diagnostic and not tool_actor.closed
            following = [*tool_history, {'role': 'model', 'parts': [{'text': '工具完成'}]}, row('下一轮')]
            diagnostic = settle(submit(6, following, '90%', session='b' * 64, tools=tools, messages_history=True))
            assert diagnostic['auto_compact_override'] == '90%' and diagnostic['compact_restart'] is True
            assert tool_actor.closed and actors[-1].compact == '90%' and actors[-1].previous is not None

            # 清空恢复原厂默认，同样在下一轮换进程。
            count = len(actors)
            diagnostic = settle(submit(7, [*following, row('合成回复', 'model'), row('清空阈值')], session='b' * 64,
                                       tools=tools, messages_history=True))
            assert diagnostic['auto_compact_override'] == '' and diagnostic['compact_restart'] is True
            assert len(actors) == count + 1 and actors[-1].compact == ''

            try:
                submit(8, [row('无效阈值')], '120%', session='c' * 64)
            except InputError as error:
                assert str(error) == 'invalid_auto_compact_override'
            else:
                raise AssertionError('无效阈值进入了原厂进程')
            assert not any(item.get('request_id') == str(UUID(int=8)) for item in events)
        finally:
            owner.close()

# 未保留会话的单轮直接按阈值启动。
with patch.object(interactive, 'Conversation') as conversation:
    interactive.run_turn(0, Path('/nonexistent'), {}, '', 'fixture', '问题', 0, Event(), None, compact='0.5M')
assert conversation.call_args.kwargs['compact'] == '0.5M'
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_paste_waits_before_enter_and_cancel_clears_enter(self) -> None:
        """用真实 PTY 核对从端队列排空、重绘静默窗口上限、查询回包顺序与取消清理，防止回车被吞或饿死。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import select
import sys
import tty
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive
from agy_runtime.contract import InputError

poll = select.select

def read_input(slave):
    assert poll([slave], [], [], 1)[0]
    return os.read(slave, 4096)

for echo_delay, cancel_at in ((.008, None), (.120, None), (None, None), (.500, None),
                              (None, 'echo'), (.120, 'settle'), (.120, 'submit')):
    master, slave = os.openpty()
    try:
        tty.setraw(slave)
        terminal = interactive.Terminal.__new__(interactive.Terminal)
        terminal.pending, terminal.partial = bytearray(), b''
        terminal.master, terminal.process = master, SimpleNamespace(poll=lambda: None)
        rendered = []
        terminal.projection = SimpleNamespace(feed=rendered.append)
        clock = [10.]
        deadline, cancelled = 15., Event()
        calls = []

        def before_write():
            assert not poll([slave], [], [], 0)[0]
            calls.append('开始写入')

        with patch.object(interactive.time, 'monotonic', side_effect=lambda: clock[0]):
            diagnostic = interactive.AttemptDiagnostics()
            terminal.send('合成提示\n下一行', before_write=before_write, diagnostic=diagnostic)
            terminal.advance(deadline, cancelled)
            assert calls == ['开始写入'] and not terminal.pending
            assert read_input(slave) == b'\x1b[200~' + '合成提示\n下一行'.encode() + b'\x1b[201~'
            if echo_delay is None or echo_delay > .075:
                # 冷启动尚未回显时，经过旧的 75 毫秒定时点也不能提交。
                clock[0] = 10.075
                terminal.advance(deadline, cancelled)
                assert not poll([slave], [], [], 0)[0] and not diagnostic.facts
            submit_at = 10. + interactive.PASTE_ECHO_TIMEOUT_SECONDS
            if echo_delay is not None:
                clock[0] = 10. + echo_delay
                os.write(slave, b'editor redraw')
                assert poll([master], [], [], 1)[0]
                assert terminal.advance(deadline, cancelled)
                assert rendered == [b'editor redraw']
                assert not poll([slave], [], [], 0)[0] and not diagnostic.facts
                submit_at = min(clock[0] + interactive.PASTE_SETTLE_SECONDS,
                                10. + interactive.PASTE_MAX_WAIT_SECONDS)
            clock[0] = submit_at - .001
            terminal.advance(deadline, cancelled)
            assert not poll([slave], [], [], 0)[0] and not diagnostic.facts
            if cancel_at:
                def cancel_on_writable(*args):
                    readiness = poll(*args)
                    assert readiness[1] == [master]
                    cancelled.set()
                    return readiness

                if cancel_at == 'submit':
                    # 即便 select 已报告可写，也要核对写入前到达的取消。
                    clock[0] = submit_at
                    selecting = patch.object(interactive.select, 'select', side_effect=cancel_on_writable)
                else:
                    cancelled.set()
                    selecting = nullcontext()
                with selecting:
                    try:
                        terminal.advance(deadline, cancelled)
                    except InputError as error:
                        assert str(error) == 'request_cancelled'
                    else:
                        raise AssertionError('提交键写入前应接收取消')
                actor = interactive.Conversation.__new__(interactive.Conversation)
                actor.terminal, actor.closed, actor.resume = terminal, False, None
                actor.home, actor.cursor, actor.prompt, actor.model = None, -1, '合成提示', 'fixture'
                actor.after_planner, actor.input_image_count = None, 0
                with patch.object(interactive, '_answer', return_value=(None, {'cancelled_step': 1}, None, None, None)):
                    actor._interrupt()
                assert read_input(slave) == b'\x1b' and not diagnostic.facts
            else:
                clock[0] = submit_at
                terminal.advance(deadline, cancelled)
                assert read_input(slave) == b'\r' and 'prompt_written_ms' in diagnostic.facts

            clock[0] = 11.
            os.write(slave, b'after')
            assert poll([master], [], [], 1)[0]
            terminal.advance(deadline, Event())
            assert (terminal.prompt_submit_at is None and terminal.prompt_submit_cap is None
                    and not terminal.awaiting_paste_echo)
            assert not poll([slave], [], [], 0)[0] and calls == ['开始写入']
    finally:
        os.close(slave)
        os.close(master)

# 未被从端消费完（FIONREAD > 0）时，即便有无关重绘或超过无回显超时也不能把 \r 拼在粘贴尾后；
# 消费完后多帧重绘顺延静默窗口，且受 PASTE_MAX_WAIT_SECONDS 封顶绝不饿死；查询回包先于回车写出。
master, slave = os.openpty()
try:
    tty.setraw(slave)
    terminal = interactive.Terminal.__new__(interactive.Terminal)
    terminal.pending, terminal.partial = bytearray(), b''
    terminal.master, terminal.process = master, SimpleNamespace(poll=lambda: None)
    terminal.projection = SimpleNamespace(feed=lambda _: None)
    clock = [20.]
    deadline, cancelled = 30., Event()
    with patch.object(interactive.time, 'monotonic', side_effect=lambda: clock[0]):
        diagnostic = interactive.AttemptDiagnostics()
        terminal.send('大正文粘贴测试', diagnostic=diagnostic)
        terminal.advance(deadline, cancelled)
        assert not terminal.pending and terminal.awaiting_paste_echo
        # 从端尚未读取粘贴字节：过超时且产生无关启动重绘仍绝不写 \r。
        clock[0] = 20. + interactive.PASTE_ECHO_TIMEOUT_SECONDS + .2
        os.write(slave, b'startup spinner')
        assert poll([master], [], [], 1)[0]
        assert terminal.advance(deadline, cancelled)
        assert terminal.awaiting_paste_echo and 'prompt_written_ms' not in diagnostic.facts
        raw_paste = read_input(slave)
        assert raw_paste == b'\x1b[200~' + '大正文粘贴测试'.encode() + b'\x1b[201~'
        # 从端消费后进入多帧重绘：第二帧把提交时间向后推一个静默窗口，但持续重绘到上限后仍强制提交。
        drain_t = clock[0]
        cap = drain_t + interactive.PASTE_MAX_WAIT_SECONDS
        clock[0] = drain_t + .05
        os.write(slave, b'paste frame 1')
        assert poll([master], [], [], 1)[0]
        terminal.advance(deadline, cancelled)
        first_submit = clock[0] + interactive.PASTE_SETTLE_SECONDS
        clock[0] = drain_t + .12
        os.write(slave, b'paste frame 2')
        assert poll([master], [], [], 1)[0]
        terminal.advance(deadline, cancelled)
        assert terminal.prompt_submit_at == clock[0] + interactive.PASTE_SETTLE_SECONDS > first_submit
        # 持续心跳重绘每 0.08s 到达一次，必须在 cap 准时提交，不能饿死。
        t = clock[0] + .08
        while t < cap:
            clock[0] = t
            os.write(slave, b'cursor blink')
            assert poll([master], [], [], 1)[0]
            terminal.advance(deadline, cancelled)
            assert not poll([slave], [], [], 0)[0] and 'prompt_written_ms' not in diagnostic.facts
            t += .08
        # 到达上限时若同时收到终端查询 \x1b[6n，查询回包须优先于 \r 写出。
        clock[0] = cap
        os.write(slave, b'\x1b[6n')
        assert poll([master], [], [], 1)[0]
        terminal.advance(deadline, cancelled)
        assert read_input(slave) == b'\x1b[1;1R' and 'prompt_written_ms' not in diagnostic.facts
        terminal.advance(deadline, cancelled)
        assert read_input(slave) == b'\r' and 'prompt_written_ms' in diagnostic.facts
finally:
    os.close(slave)
    os.close(master)
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_diagnostic_uses_written_bytes_and_current_cli_log(self) -> None:
        """部分写入、历史日志和私有错误正文都不能成为新的提交证据。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import select
import sys
import tempfile
import termios
import time
import tty
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive
from agy_runtime.contract import InputError

terminal = interactive.Terminal.__new__(interactive.Terminal)
terminal.pending = bytearray(b'prior-terminal-reply')
terminal.process = SimpleNamespace(poll=lambda: None)
terminal.master = 3
attempt = interactive.AttemptDiagnostics()
started = Mock()
terminal.send('合成提示', before_write=started, diagnostic=attempt)
end_of_paste = len(terminal.pending)
following = b'following-terminal-reply'
terminal.pending.extend(following)
clock = [time.monotonic()]
with (patch.object(interactive.time, 'monotonic', side_effect=lambda: clock[0]),
      patch.object(interactive.select, 'select', side_effect=lambda reads, writes, *_: ([], writes, [])),
      patch.object(interactive.os, 'write', side_effect=[2, BlockingIOError(), end_of_paste - 2, len(following), 1])):
    deadline = clock[0] + 5
    cancel = Event()
    terminal.advance(deadline, cancel)
    terminal.advance(deadline, cancel)
    assert 'prompt_written_ms' not in attempt.facts
    terminal.advance(deadline, cancel)
    assert terminal.pending == following
    terminal.advance(deadline, cancel)
    assert not terminal.pending and 'prompt_written_ms' not in attempt.facts
    # 无终端回显时由等待上限触发提交。
    clock[0] += interactive.PASTE_ECHO_TIMEOUT_SECONDS
    terminal.advance(deadline, cancel)
    assert 'prompt_written_ms' in attempt.facts
    started.assert_called_once()

master, slave = os.openpty()
try:
    terminal.master = master
    terminal.process = SimpleNamespace(pid=os.getpid())
    settings = termios.tcgetattr(slave)
    tty.setraw(slave)
    payload = b'queued terminal input'
    os.write(master, payload)
    assert select.select([slave], [], [], 1)[0]
    snapshot = interactive.AttemptDiagnostics()
    terminal.observe_input_stall(snapshot)
    assert snapshot.facts['pty_pending_input_bytes'] == len(payload)
    assert os.read(slave, len(payload)) == payload
    terminal.observe_input_stall(snapshot)
    assert snapshot.facts['pty_pending_input_bytes'] == 0
    settings[3] |= termios.ICANON
    termios.tcsetattr(slave, termios.TCSANOW, settings)
    canonical = interactive.AttemptDiagnostics()
    terminal.observe_input_stall(canonical)
    assert 'pty_pending_input_bytes' not in canonical.facts
finally:
    os.close(slave)
    os.close(master)

with tempfile.TemporaryDirectory() as directory:
    home = Path(directory)
    log = home / interactive.TRANSCRIPT.parent / 'log' / 'cli-20261207_090000.log'
    log.parent.mkdir(parents=True)
    prefix = b'E1207 09:00:00.000001 9 errorreport.go:282] agent executor error: generating and executing: '
    rate_limit = prefix + b'Error 429, Message: synthetic-private-detail, Status: RESOURCE_EXHAUSTED, Details: []\n'
    log.write_bytes(rate_limit)
    projection = SimpleNamespace(_visible_rows=lambda: [])
    cursor = interactive._log_cursor(home, projection)
    silent = interactive.AttemptDiagnostics()
    silent.failure(InputError('request_cancelled'), cursor)
    assert silent.facts == {}
    with log.open('ab') as stream:
        stream.write(prefix + b'request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": '
                     b'oauth2: token expired and refresh token is not set\n')
    attempt.failure(InputError('request_cancelled'), cursor)
    assert attempt.facts['error_code'] == 'oauth_token_expired'
    assert 'oauth2: token expired' in attempt.facts['cli_error_log']
    assert set(attempt.facts) == {'prompt_written_ms', 'error_code', 'cli_error_log'}
    cursor = interactive._log_cursor(home, projection)
    with log.open('ab') as stream:
        stream.write(b'I1207 09:00:01.000001 9 run.go:308] Run: attempt 1 failed '
                     b'(transport error (ResourceExhausted, HTTP 429): synthetic-private-message), retrying in 4s\n')
    limited = interactive.AttemptDiagnostics()
    limited.failure(InputError('request_deadline_exceeded'), cursor)
    assert limited.facts['error_code'] == 'provider_rate_limit' and limited.facts['provider_http_status'] == 429
    assert 'ResourceExhausted, HTTP 429' in limited.facts['cli_error_log']
    assert limited.upstream_error() == {'code': 429, 'status': 'RESOURCE_EXHAUSTED'}
    cursor = interactive._log_cursor(home, projection)
    with log.open('ab') as stream:
        stream.write(prefix + b'Error 503, Message: synthetic-private-detail, Status: UNAVAILABLE, Details: []\n')
    unavailable = interactive.AttemptDiagnostics()
    unavailable.failure(InputError('agy_tui_native_error'), cursor)
    assert unavailable.upstream_error() == {'code': 503, 'status': 'UNAVAILABLE'}
    assert 'Error 503' in unavailable.facts['cli_error_log']
    assert silent.upstream_error() is None and attempt.upstream_error() is None
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_live_cli_log_ends_abandoned_turns(self) -> None:
        """一轮进行中识别原厂放弃本轮的执行器错误，保留 400 错误卡、重试、旧日志和慢模型的原行为。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive
from agy_runtime.contract import InputError

line = interactive._executor_line
prefix = b'E1209 09:00:00.000001 9 errorreport.go:282] agent executor error: generating and executing: '
model = b'request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": '
limited = (b'I1209 09:00:01.000001 9 run.go:308] Run: attempt 1 failed '
           b'(transport error (ResourceExhausted, HTTP 429): synthetic-private-message), retrying in 4s')
expired = prefix + model + b'oauth2: token expired and refresh token is not set'
refused = prefix + model + b'oauth2: "invalid_grant" "managed credential unavailable"'
unavailable = prefix + b'Error 503, Message: synthetic-private-detail, Status: UNAVAILABLE, Details: []'
rejected_text = ('agent executor error: generating and executing: Error 400, Message: Invalid value at '
                 'generationConfig.topK, Status: INVALID_ARGUMENT, Details: []')
rejected = b'E1209 09:00:02.000001 9 errorreport.go:282] ' + rejected_text.encode()

# 日志分类：重试不终止，未列举的执行器错误兜底终止，取消回执与可留空的无输出错误交给原档案。
assert line(limited) == ('retrying', {'error_code': 'provider_rate_limit', 'provider_http_status': 429})
assert line(b'I1209 09:00:01.000001 9 run.go:308] Run: attempt 2 failed '
            b'(transport error (Unavailable, HTTP 503): x), retrying in 2s') == ('retrying', {})
assert line(expired) == ('terminal', {'error_code': 'oauth_token_expired'})
assert line(prefix + model + b'proxyconnect tcp: dial tcp 10.0.0.1:8080: connection refused') == (
    'terminal', {'error_code': 'model_proxy_error'})
assert line(refused) == ('terminal', {})
assert line(refused, True) == ('terminal', {'error_code': 'managed_credential_unavailable'})
assert line(unavailable) == ('terminal', {'error_code': 'provider_unavailable', 'provider_http_status': 503})
assert line(prefix + b'Error 503, Message: x, Status: INTERNAL, Details: []') == ('terminal', {})
# 1.5.20 实际写出的模型调用失败形状。
transport = b'transport error (Unauthenticated, HTTP 401): private: UNAUTHENTICATED (code 401): private'
assert line(prefix + transport) == ('terminal', {'error_code': 'provider_authentication', 'provider_http_status': 401})
assert line(prefix + b'transport error (DeadlineExceeded, HTTP 504): x') == (
    'terminal', {'error_code': 'provider_timeout', 'provider_http_status': 504})
assert line(prefix + b'transport error (InvalidArgument, HTTP 400): x')[0] == 'model_input'
assert line(prefix + b'transport error (Internal, HTTP 503): x') == ('terminal', {})
assert line(b'E1209 09:00:00.000001 9 errorreport.go:282] conversation title generation for x: ' + transport) is None
assert line(rejected) == ('model_input', {'error_code': 'provider_rejected_input', 'provider_http_status': 400})
assert line(prefix + b'context canceled') == ('ignored', {})
assert line(prefix + model + b'context canceled') == ('ignored', {})
assert line(prefix + interactive.EMPTY_MODEL_OUTPUT_ERROR.encode()) == ('ignored', {})
assert line(prefix + b'something new from the vendor') == ('terminal', {})
assert line(b'I1209 09:00:00.000001 9 file_watcher.go:88] noise') is None

clock = [100.0]
border = '─' * 12
old_id = 'Error ID: 00000000-0000-4000-8000-000000000000-1'
new_id = 'Error ID: 00000000-0000-4000-8000-000000000000-2'


def card(text, receipt=new_id):
    return ['⚠ ' + text, receipt, '', border, '>', border, '? for shortcuts']


def fixture(logs=True):
    home = Path(tempfile.mkdtemp())
    folder = home / interactive.TRANSCRIPT.parent / 'log'
    if logs:
        folder.mkdir(parents=True)
    state = {'rows': card('agent executor error: generating and executing: old', old_id), 'busy': False}
    view = SimpleNamespace(screen=SimpleNamespace(columns=12), _visible_rows=lambda: state['rows'],
                           busy=lambda: state['busy'])
    return home, folder, state, SimpleNamespace(has_error_card=False, projection=view)


def append(path, *rows):
    with path.open('ab') as stream:
        stream.write(b''.join(row + b'\n' for row in rows))


def failed(watch, diagnostic):
    try:
        watch.check(diagnostic)
    except InputError as error:
        assert str(error) == 'agy_tui_native_error'
        return True
    return False


with (patch.object(interactive.time, 'monotonic', lambda: clock[0]),
      patch.object(interactive, 'LIVE_ERROR_POLL_SECONDS', 0)):
    # 提交前的旧错误行和旧错误卡不触发；重试行不终止；新错误卡回到编辑区后立即结束本轮。
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261209_090000.log'
    append(log, expired)
    cursor = interactive._log_cursor(home, terminal.projection)
    watch = interactive._ExecutorWatch(home, terminal, cursor)
    attempt = interactive.AttemptDiagnostics()
    assert not failed(watch, attempt)
    append(log, limited)
    assert not failed(watch, attempt) and watch.pending is None
    append(log, expired)
    assert not failed(watch, attempt)
    clock[0] += 1
    assert not failed(watch, attempt)
    state['rows'] = card('agent executor error: generating and executing: expired')
    terminal.has_error_card = True
    assert failed(watch, attempt) and attempt.facts['error_code'] == 'oauth_token_expired'
    assert 'oauth2: token expired' in attempt.facts['cli_error_log']

    # 没有错误卡时等宽限；期间的新输出撤销；终端仍在生成时延长等待，上游状态经现有投影交出。
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261209_090000.log'
    log.write_bytes(b'')
    watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection))
    attempt = interactive.AttemptDiagnostics()
    append(log, unavailable)
    assert not failed(watch, attempt)
    clock[0] += interactive.EXECUTOR_SETTLE_SECONDS - .1
    assert not failed(watch, attempt)
    watch.progress()
    clock[0] += 10
    assert not failed(watch, attempt)
    append(log, unavailable)
    assert not failed(watch, attempt)
    state['busy'] = True
    clock[0] += interactive.EXECUTOR_SETTLE_SECONDS + .1
    assert not failed(watch, attempt)
    clock[0] += interactive.EXECUTOR_BUSY_SECONDS
    assert failed(watch, attempt)
    assert attempt.upstream_error() == {'code': 503, 'status': 'UNAVAILABLE'}

    # 400 日志先于错误卡落盘时不误杀，错误卡出现后沿原路径保留公开字段。
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261209_090000.log'
    log.write_bytes(b'')
    watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection))
    append(log, rejected)
    assert not failed(watch, None)
    state['rows'] = card(rejected_text)
    terminal.has_error_card = True
    assert not failed(watch, None)
    try:
        interactive._model_input_error(terminal.projection, watch.cursor())
    except interactive.ModelInputError as error:
        assert (error.canonical, error.public_field) == ('INVALID_ARGUMENT', 'generationConfig.topK')
    else:
        raise AssertionError('400 错误卡没有沿原路径收口')
    # 只有 400 日志而没有错误卡时，宽限后按执行器错误结束，不投影公开 400。
    quiet = fixture()[3]
    watch = interactive._ExecutorWatch(home, quiet, interactive._log_cursor(home, quiet.projection))
    attempt = interactive.AttemptDiagnostics()
    append(log, rejected)
    assert not failed(watch, attempt)
    clock[0] += interactive.EXECUTOR_SETTLE_SECONDS
    assert failed(watch, attempt)
    assert attempt.facts['error_code'] == 'provider_rejected_input' and attempt.facts['provider_http_status'] == 400
    assert 'generationConfig.topK' in attempt.facts['cli_error_log']
    assert attempt.upstream_error() is None

    # 提交时还没有日志目录：之后新建的本进程日志从头读取，未列举的错误兜底为 CLI 执行失败。
    home, folder, state, terminal = fixture(logs=False)
    assert interactive._log_cursor(home, terminal.projection) is None
    watch = interactive._ExecutorWatch(home, terminal, None)
    attempt = interactive.AttemptDiagnostics()
    assert not failed(watch, attempt) and watch.cursor() is None
    folder.mkdir(parents=True)
    log = folder / 'cli-20261209_091000.log'
    append(log, refused)
    assert not failed(watch, attempt) and watch.cursor()[:4] == (log, log.stat().st_dev, log.stat().st_ino, 0)
    clock[0] += interactive.EXECUTOR_SETTLE_SECONDS
    assert failed(watch, attempt) and attempt.facts['error_code'] == 'cli_execution_error'
    assert 'managed credential unavailable' in attempt.facts['cli_error_log']
    # 本轮开始后本机刷新端点拒绝过刷新时，同一行归因为网关尚未送来可用凭据。
    relay = SimpleNamespace(refused_since=lambda moment: moment <= clock[0])
    watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection), relay)
    attempt = interactive.AttemptDiagnostics()
    append(log, refused)
    assert not failed(watch, attempt)
    clock[0] += interactive.EXECUTOR_SETTLE_SECONDS
    assert failed(watch, attempt) and attempt.facts['error_code'] == 'managed_credential_unavailable'
    assert 'managed credential unavailable' in attempt.facts['cli_error_log']
    timed_out = interactive.AttemptDiagnostics()
    timed_out.failure(InputError('request_cancelled'), watch.cursor(), relay_refused=True)
    assert timed_out.facts['error_code'] == 'managed_credential_unavailable'
    assert 'managed credential unavailable' in timed_out.facts['cli_error_log']
    assert not interactive._ExecutorWatch(home, terminal, None).relay_refused()

    # 坐标指向旧进程的日志：同 HOME 新进程的日志从头读取，旧日志后续追加的行不再计入。
    home, folder, state, terminal = fixture()
    old = folder / 'cli-20261209_090000.log'
    append(old, b'I1209 startup')
    watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection))
    newer = folder / 'cli-20261209_092000.log'
    append(newer, b'I1209 new process', expired)
    append(old, unavailable)
    attempt = interactive.AttemptDiagnostics()
    assert not failed(watch, attempt) and watch.cursor()[0] == newer
    clock[0] += interactive.EXECUTOR_SETTLE_SECONDS
    assert failed(watch, attempt) and attempt.facts['error_code'] == 'oauth_token_expired'
    assert 'oauth2: token expired' in attempt.facts['cli_error_log']

    # 发送前资格拦截（SendUserMessage failed）多行记录与完整验证链接实时快速失败，并合并同轮 403 JSON 额外错误。
    verify_url = (
        'https://accounts.google.com/v3/signin/continue?plt=TEST_PLT_TOKEN'
        '&continue=https://developers.google.com/gemini-code-assist/auth/auth_success_gemini&sarp=1&scc=1'
    )
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261210_024422.log'
    append(log, b'E1210 02:44:22.997863 1 launchsteps.go:108] Failed to resolve GeminiDir ".gemini": noise')
    watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection))
    attempt = interactive.AttemptDiagnostics()
    append(
        log,
        b'W1210 02:44:25.059753 470 conversation_manager.go:1042] Not sending user message: Eligibility check failed: Your current account is not eligible for Antigravity. Verify your account to continue.',
        b'',
        b'Please verify your account in your browser to continue:',
        verify_url.encode(),
        b'E1210 02:44:25.059877 470 input_loop.go:1247] SendUserMessage failed: send failed; already reported to the user: Eligibility check failed: Your current account is not eligible for Antigravity. Verify your account to continue.',
        b'',
        b'Please verify your account in your browser to continue:',
        verify_url.encode(),
        b'I1210 02:44:25.450212 148 http_helpers.go:1026] Failed to make code assist backend request (https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary): {',
        b'  "error": { "code": 403, "message": "Verify your account to continue.", "status": "PERMISSION_DENIED" }',
        b'}',
        b'W1210 02:44:25.450397 148 cache.go:169] Cache(retrieveUserQuotaSummary): Singleflight refresh failed',
    )
    assert not failed(watch, attempt)
    clock[0] += interactive.EXECUTOR_SETTLE_SECONDS
    assert failed(watch, attempt)
    assert attempt.facts['error_code'] == 'account_verification_required'
    assert attempt.facts['validation_url'] == verify_url
    assert 'SendUserMessage failed:' in attempt.facts['cli_error_log']
    assert 'retrieveUserQuotaSummary' in attempt.facts['cli_error_log']
    assert 'Not sending user message:' not in attempt.facts['cli_error_log']
    assert 'Failed to resolve GeminiDir' not in attempt.facts['cli_error_log']
    # 兜底失败归因与 Go panic / 其它资格拒绝同样附带原文日志，且非验证类取消行不误触发。
    fallback = interactive.AttemptDiagnostics()
    fallback.failure(InputError('request_cancelled'), watch.cursor())
    assert fallback.facts['error_code'] == 'account_verification_required'
    assert fallback.facts['validation_url'] == verify_url
    assert line(b'E1210 02:44:25.059877 470 input_loop.go:1247] SendUserMessage failed: Eligibility check failed: region unsupported') == (
        'terminal', {'error_code': 'account_ineligible'})
    assert line(b'E1210 02:44:25.059877 470 input_loop.go:1247] SendUserMessage failed: context canceled') == ('ignored', {})
    # 资格检查依赖的只读请求可能在建连时就失败。实时监听与事后诊断都不能据此停用账号。
    eligibility = (b'E1216 17:02:11.611255 623 input_loop.go:1247] SendUserMessage failed: '
                   b'send failed; already reported to the user: Eligibility check failed: ')
    info = b'Get "https://www.googleapis.com/oauth2/v2/userinfo": '
    for failure, expected in (
            (info + b'Service Unavailable', 'model_proxy_error'),
            (info + b'Bad Gateway', 'model_proxy_error'),
            (info + b'proxyconnect tcp: dial tcp: connection refused', 'model_proxy_error'),
            (info + b'dial tcp: lookup www.googleapis.com: no such host', 'model_dns_error'),
            (info + b'net/http: TLS handshake timeout', 'model_tls_error'),
            (info + b'context deadline exceeded', 'model_io_timeout'),
            (info + b'EOF', 'model_connection_error'),
            (b'transport error (Unavailable, HTTP 503): service unavailable', 'model_connection_error'),
            (b'Account ineligible', 'account_ineligible'),
            (b'Your current account is not eligible for Antigravity.', 'account_ineligible'),
            (b'VALIDATION_REQUIRED: Verify your account to continue.', 'account_verification_required')):
        assert line(eligibility + failure) == ('terminal', {'error_code': expected}), failure
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261216_170210.log'
    append(log, b'I1216 startup')
    watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection))
    attempt = interactive.AttemptDiagnostics()
    append(log, eligibility + info + b'Service Unavailable')
    assert not failed(watch, attempt)
    clock[0] += interactive.EXECUTOR_SETTLE_SECONDS
    assert failed(watch, attempt)
    fallback = interactive.AttemptDiagnostics()
    fallback.failure(InputError('agy_tui_native_error'), watch.cursor())
    for sample in (attempt, fallback):
        assert sample.facts['error_code'] == 'model_proxy_error'
        assert sample.upstream_error() is None and 'provider_http_status' not in sample.facts
        assert 'validation_url' not in sample.facts
        assert 'Service Unavailable' in sample.facts['cli_error_log']
    # 冷启动早于提交偏移记录的验证链接兜底提取 + CLI panic 堆栈采集。
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261210_025000.log'
    append(log,
           b'I1210 02:50:00.100000 148 http_helpers.go:1026] Failed to make code assist backend request: {"validation_url":"' + verify_url.encode() + b'"}')
    cursor = interactive._log_cursor(home, terminal.projection)
    append(log, b'E1210 02:50:02.000000 470 input_loop.go:1247] SendUserMessage failed: Eligibility check failed: Verify your account to continue.')
    cold_verify = interactive.AttemptDiagnostics()
    cold_verify.failure(InputError('request_cancelled'), cursor)
    assert cold_verify.facts['error_code'] == 'account_verification_required'
    assert cold_verify.facts['validation_url'] == verify_url
    cursor = interactive._log_cursor(home, terminal.projection)
    append(log, b'Caught panic:', b'runtime error: invalid memory address or nil pointer dereference', b'goroutine 503 [running]:')
    crashed = interactive.AttemptDiagnostics()
    crashed.failure(InputError('agy_tui_process_ended'), cursor)
    assert crashed.facts['error_code'] == 'cli_process_exited'
    assert 'Caught panic:' in crashed.facts['cli_error_log'] and 'nil pointer dereference' in crashed.facts['cli_error_log']

    # 残行等写完再判断；超长残行跳到下一行；取消回执和无输出错误不触发。
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261209_090000.log'
    log.write_bytes(b'')
    watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection))
    with log.open('ab') as stream:
        stream.write(expired[:40])
    assert not failed(watch, None) and watch.pending is None
    append(log, expired[40:])
    assert not failed(watch, None) and watch.pending[0] == 'terminal'
    watch.progress()
    # 超长行的剩余部分不能当成新的一行，即使它恰好像执行器错误。
    with log.open('ab') as stream:
        stream.write(b'x' * (interactive.LOG_LINE_BYTES + 1))
    assert not failed(watch, None)
    append(log, expired, prefix + b'context canceled', prefix + interactive.EMPTY_MODEL_OUTPUT_ERROR.encode())
    state['rows'] = card('agent executor error: generating and executing: canceled')
    terminal.has_error_card = True
    clock[0] += interactive.EXECUTOR_BUSY_SECONDS
    assert not failed(watch, None) and watch.pending is None

    # 同名日志被替换后不再据此判断，沿原截止收口。
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261209_090000.log'
    append(log, b'I1209 startup')
    watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection))
    # 先建新文件再替换名称，避免文件系统复用原 inode。
    replacement = folder / 'replacement.tmp'
    append(replacement, b'I1209 replaced', expired)
    os.replace(replacement, log)
    clock[0] += interactive.EXECUTOR_BUSY_SECONDS
    assert not failed(watch, None) and watch.disabled

    # 等待循环接入：本轮用户步尚未写入档案时，错误卡和执行器日志仍被识别。
    home, folder, state, terminal = fixture()
    log = folder / 'cli-20261209_090000.log'
    log.write_bytes(b'')
    actor = interactive.Conversation.__new__(interactive.Conversation)
    actor.home, actor.resume, actor.cursor, actor.prompt, actor.model = home, None, -1, '问题', 'fixture'
    actor.after_planner, actor.page_reader, actor.input_image_count, actor.worker_id = None, None, 0, 'worker'

    def run(actions):
        terminal.pending, terminal.prompt_submit_at, terminal.has_error_card = False, None, False
        terminal.advance = lambda *_: next(actions)()
        actor.terminal = terminal
        watch = interactive._ExecutorWatch(home, terminal, interactive._log_cursor(home, terminal.projection))
        with patch.object(interactive, '_answer', return_value=(None, None, False, None, None)):
            return actor._wait(None, None, None, None, diagnostic=attempt, watch=watch)

    def show(text, receipt):
        state['rows'] = card(text, receipt)
        terminal.has_error_card = True

    attempt = interactive.AttemptDiagnostics()
    try:
        run(iter([lambda: append(log, refused),
                  lambda: show('agent executor error: generating and executing: x', new_id)]))
    except InputError as error:
        assert str(error) == 'agy_tui_native_error' and attempt.facts['error_code'] == 'cli_execution_error'
        assert 'managed credential unavailable' in attempt.facts['cli_error_log']
    else:
        raise AssertionError('执行器错误没有结束等待')
    attempt = interactive.AttemptDiagnostics()
    try:
        run(iter([lambda: append(log, rejected),
                  lambda: show(rejected_text, 'Error ID: 00000000-0000-4000-8000-000000000000-3')]))
    except interactive.ModelInputError as error:
        assert error.public_field == 'generationConfig.topK'
    else:
        raise AssertionError('无用户步时 400 错误卡没有收口')
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_releases_failed_session_and_keeps_submitted_prompt_guard(self) -> None:
        """覆盖进程退出、终态暂存失败和同会话的安全冷恢复。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import json
import os
import sqlite3
import sys
import tempfile
import time
from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import system_prompt
from agy_runtime import tui_supervisor as supervisor
from agy_runtime.contract import InputError
from agy_runtime.progress_prompt import PROGRESS_INSTRUCTION
from agy_runtime.subagent_prompt import SUBAGENT_INSTRUCTION
from runtime_files import atomic_json

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'
submitted, exit_process, tool_waiting = Event(), Event(), Event()
text_waiting, recovery_writing, finish_recovery = Event(), Event(), Event()
events, actors, delivered, prompts = [], [], [], []
fetch_calls = [
    {'id': 'fetch-call', 'name': 'WebFetch', 'args': {'url': 'https://example.invalid/fixture'}},
    {'id': 'fetch-other-call', 'name': 'Bash', 'args': {'command': 'printf synthetic'}},
]

def capture(event):
    native = event.get('event', {})
    if native.get('code') == 'agy_tui_process_ended':
        assert owner.running == 0 and not owner.attached, '失败送达时应已释放会话'
    if native.get('type') == 'tool_turn_finalized':
        raise OSError('合成终态暂存故障')
    events.append(event)
    if native.get('native_tool_pending'):
        tool_waiting.set()

class Actor(supervisor.interactive.Conversation):
    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, history=None, system='',
                 compact='', relay=None):
        self.home = folder / 'home'
        self.compact = compact
        self.tools = tools or []
        self.history = history or (supervisor.tui_history.restore(folder, previous['client_history'])
                                   if previous and previous.get('client_history') else None)
        if history is not None:
            history.save(folder)
        self.previous = previous
        self.model = model
        self.system = system
        self.inherit_mcp = previous.get('inherit_mcp') if previous else bool(self.tools or history and history.reader)
        self.closed = False
        self.caller = None
        self.terminal = SimpleNamespace(process=Mock())
        self.terminal.process.poll.return_value = None
        self.terminal.close = Mock(side_effect=self.stop)
        actors.append(self)

    def stop(self):
        self.terminal.process.poll.return_value = 1

    def ask(self, prompt, until, cancelled, *, before_write, **options):
        if prompt == '新工作区在提交前失败':
            raise InputError('agy_tui_start_failed')
        prompts.append((prompt, bool(options.get('images'))))
        before_write()
        options['diagnostic'].observe('prompt_written_ms')
        if prompt in ('升级后提交超时', '原生预算先到'):
            raise InputError('request_deadline_exceeded')
        answer = {'session': str(UUID(int=len(actors))), 'worker_id': str(UUID(int=99)),
                  'step': 1, 'text': '合成回复', 'usage': {}}
        if prompt == '已完成文本问题':
            app = self.home / supervisor.interactive.TRANSCRIPT.parent
            archive = app / 'brain' / answer['session'] / '.system_generated/logs/transcript_full.jsonl'
            archive.parent.mkdir(parents=True)
            old_steps = (
                {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                 'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                 'model': self.model, 'content': answer['text']},
            )
            archive.write_text(''.join(json.dumps(item) + '\n' for item in old_steps))
            conversations = app / 'conversations'
            conversations.mkdir()
            self.database = conversations / (answer['session'] + '.db')
            with sqlite3.connect(self.database) as db:
                db.executescript('CREATE TABLE steps(idx INTEGER,step_type INTEGER,status INTEGER);'
                                 'CREATE TABLE trajectory_meta(cascade_id TEXT); INSERT INTO steps VALUES (1,15,3);')
                db.execute('INSERT INTO trajectory_meta VALUES (?)', (answer['session'],))
        if prompt in ('方案 A', '方案 B', '用户已取消', '有新原生步骤', '带工具轮取消'):
            if prompt == '有新原生步骤':
                # 原厂库比终态转录更早记录输入，不能只凭旧转录放行。
                with sqlite3.connect(self.database) as db:
                    db.execute('INSERT INTO steps VALUES (2,15,8)')
            text_waiting.set()
            assert cancelled.wait(3)
            raise InputError('request_cancelled')
        if prompt in ('继续文本轮', '主轮仍在生成'):
            recovery_writing.set()
            assert finish_recovery.wait(3)
        if prompt == '原厂失败':
            submitted.set()
            assert exit_process.wait(3)
            self.stop()
            self.terminal.close.side_effect = OSError('合成终端清理故障')
            self.caller = Mock()
            self.caller.close.side_effect = OSError('合成信箱清理故障')
            raise InputError('agy_tui_process_ended')
        if prompt in ('工具等待', '回填超时'):
            answer['calls'] = [{'id': 'native-call', 'name': 'Agent', 'args': {'prompt': '合成派工'}}]
        if prompt == '普通工具等待':
            answer['calls'] = [{'id': 'bash-call', 'name': 'Bash', 'args': {'command': 'printf synthetic'}}]
        if prompt == '联网搜索工具等待':
            answer['calls'] = [{'id': 'websearch-call', 'name': 'WebSearch', 'args': {'query': 'aliyun snapshot'}}]
        if prompt == '准备两种资料':
            self.tool_session = answer['session']
            answer['calls'] = fetch_calls
        if prompt == '恢复后调用工具':
            answer['calls'] = [{'id': 'recovery-read', 'name': 'Read', 'args': {'file_path': 'synthetic.txt'}}]
        if prompt == '子轮交接':
            answer['calls'] = [{'id': 'child-result', 'name': 'SubagentHandback', 'args': {'summary': '合成子轮结果'}}]
        return answer

    def resume_tools(self, results, until, cancelled, *, on_delivered, **options):
        delivered.extend(results)
        on_delivered()
        options['diagnostic'].observe('native_model_step_ms')
        if results[0]['id'] == 'recovery-read':
            return {'session': str(UUID(int=len(actors))), 'worker_id': str(UUID(int=99)),
                    'step': 2, 'text': '恢复后工具完成', 'usage': {}}
        if results[0]['id'] == 'fetch-call':
            return {'session': self.tool_session, 'worker_id': str(UUID(int=99)),
                    'step': 2, 'text': '并行工具完成', 'usage': {}}
        failure = results[0]['response'].get('result')
        if failure in ('合成进程异常', '合成限流', '合成服务失败'):
            if failure != '合成进程异常':
                status = 429 if failure == '合成限流' else 503
                options['diagnostic'].facts.update(provider_http_status=status,
                    error_code=options['diagnostic'].PROVIDER_FAILURES[status][1])
            raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_binding')
        cancelled.set()
        raise InputError('request_cancelled')

def row(text, role='user'):
    return {'role': role, 'parts': [{'text': text}]}

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 14, 'environment_id': '1' * 32, 'environment_generation': 68}
    now = int(time.time() * 1000)
    config = {**binding, 'source_sha256': supervisor.interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 1}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(supervisor.interactive, 'Conversation', Actor),
          patch.object(supervisor.interactive, 'NATIVE_HISTORY', False)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(number, contents, session='a' * 64, tools=None, generation=1, system=None, tool_config=None,
                   model='gemini-3.8-flash-low', **handoff):
            request = str(UUID(int=number))
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': request,
                'client_session': session, 'credential_snapshot': {'account_id': 14, 'credential_generation': generation,
                    'access_token': f'synthetic-token-{generation}', 'expires_at': now + 60000, 'email': 'agent@example.invalid'},
                'api_token_id': 3, 'model': model, 'native_model': 'MODEL_GEMINI_3_8_FLASH',
                'deadline_unix_ms': now + 20000, 'capture_enabled': False,
                'body': {'contents': contents, **({'tools': tools} if tools else {}),
                         **({'toolConfig': tool_config} if tool_config else {}),
                         **({'systemInstruction': {'parts': [{'text': system}]}} if system else {})}, **handoff})
            return request

        def settle(request):
            with owner.condition:
                assert owner.condition.wait_for(lambda: request in owner.finished, timeout=3)
                assert owner.running == 0 and not owner.attached and not owner.jobs
            return [item for item in events if item.get('request_id') == request]

        try:
            confirmed = [row('已完成问题'), row('合成回复', 'model')]
            assert settle(submit(1, confirmed[:1]))[-1]['status'] == 'completed'
            failed = submit(2, [row('原厂失败')])
            assert submitted.wait(3)
            try:
                submit(3, [row('同会话新问题')])
            except InputError as error:
                assert str(error) == 'agy_tui_session_busy'
            else:
                raise AssertionError('实际运行的会话被新请求占用')
            exit_process.set()
            receipt = settle(failed)[-1]
            assert receipt['status'] == 'error'
            assert receipt['tui_diagnostic']['error_code'] == 'cli_process_exited'
            assert receipt['tui_diagnostic']['prompt_written_ms'] >= 0
            assert actors[0].closed and actors[0].caller.close.called
            try:
                submit(4, [*confirmed, row('原厂失败')])
            except InputError as error:
                assert str(error) == 'agy_tui_session_uncertain'
            else:
                raise AssertionError('可能已投递的原问题再次进入物理进程')
            mismatch = settle(submit(5, [row('错误历史'), row('新问题')]))
            assert mismatch[-1]['code'] == 'agy_tui_history_mismatch' and len(actors) == 1
            assert settle(submit(6, [row('新问题')]))[-1]['status'] == 'completed'
            assert len(actors) == 2 and actors[1].home != actors[0].home and actors[1].history

            for index, original_input in enumerate(('方案 A', '方案 A', '方案 A', '原生预算先到', '用户已取消', '有新原生步骤')):
                case = 200 + 12 * index
                flags = {'session': f'{0xe1 + index:02x}' * 32, 'messages_history': True}
                old_tool_result = '已完成的旧读取结果'
                tool_history = [row('先读取文件'), {'role': 'model', 'parts': [{'functionCall': {
                    'id': 'completed-read', 'name': 'Read', 'args': {'file_path': 'old.txt'}}}]},
                    {'role': 'user', 'parts': [{'functionResponse': {
                        'id': 'completed-read', 'name': 'Read', 'response': {'result': old_tool_result}}}]}]
                confirmed_text = [*(tool_history if index == 0 else []), row('已完成文本问题'), row('合成回复', 'model')]
                assert settle(submit(case, confirmed_text[:-1], **flags))[-1]['status'] == 'completed'
                scope, _ = next(reversed(owner.idle.items()))
                state = owner.sessions / scope / 'session.json'
                text_waiting.clear()
                timed_out = submit(case + 1, [*confirmed_text, row(original_input)], **flags)
                native_deadline = original_input == '原生预算先到'
                if not native_deadline:
                    assert text_waiting.wait(3), [item for item in events if item.get('request_id') == timed_out]
                    assert not owner.cancel(timed_out, 4, first_output_timeout=True)
                    assert owner.cancel(timed_out, 3, first_output_timeout=original_input != '用户已取消')
                timeout_receipt = settle(timed_out)[-1]
                assert timeout_receipt['status'] == ('error' if native_deadline else 'cancelled')
                # 阈值随实际进程一起记录，超时诊断不追加其它字段。
                assert set(timeout_receipt['tui_diagnostic']) == {'prompt_written_ms', 'auto_compact_override'}
                if original_input in ('用户已取消', '有新原生步骤'):
                    active = supervisor.read_private(state)
                    assert active['phase'] == 'active'
                    try:
                        submit(case + 2, [*confirmed_text, row('继续文本轮')], **flags)
                    except InputError as error:
                        assert str(error) == 'agy_tui_session_uncertain'
                    else:
                        raise AssertionError('没有可信退出与输入证明的普通轮获得恢复许可')
                    if original_input == '用户已取消':
                        actor = actors[-1]
                        assert actor.closed and active['workspace'] is None
                        # 旧版精简状态有受信恢复文件时仍可接上原生确认点。
                        atomic_json(state, {'phase': 'active', 'model': active['model']})
                        archive = (actor.home / supervisor.interactive.TRANSCRIPT / active['session']
                                   / '.system_generated/logs/transcript_full.jsonl')
                        proof = {key: active[key] for key in ('model', 'request_id', 'prompt_sha256', 'session', 'step')}
                        atomic_json(state.with_name('legacy-recovery.json'), {**proof, 'schema_version': 1,
                            'scope': scope, 'source_sha256': config['source_sha256'],
                            'archive_sha256': sha256(archive.read_bytes()).hexdigest(),
                            'database_sha256': sha256(actor.database.read_bytes()).hexdigest()})
                        restored = submit(case + 3, [row('从已核验旧确认点继续')], **flags)
                        assert settle(restored)[-1]['status'] == 'completed'
                        assert actors[-1].previous['session'] == active['session']
                        assert supervisor.read_private(state.parent / 'unresolved'
                            / (active['prompt_sha256'] + '.json'))['request_id'] == timed_out
                    continue
                saved = supervisor.read_private(state)['timed_out_input']
                assert supervisor._restore_visible_history(state.parent, saved, saved['key']) == [row(original_input)]
                replay = settle(submit(case + 2, [*confirmed_text, row(original_input)], **flags))[-1]
                assert replay['code'] == 'agy_tui_session_uncertain' and replay['tui_text_timeout_replay'] is True
                assert settle(submit(case + 3, [row('失配前文'), row('继续文本轮')], **flags))[-1]['code'] == 'agy_tui_history_mismatch'
                owner.close()
                owner = supervisor.TuiSupervisor(config)
                owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
                before = len(prompts)
                recovery_writing.clear()
                finish_recovery.clear()
                prefix = [*confirmed_text, row(original_input)] if index == 0 else confirmed_text if index == 1 else []
                continued = [*prefix, row('继续文本轮')]
                resumed = submit(case + 4, continued, **flags)
                assert recovery_writing.wait(3)
                try:
                    submit(case + 5, continued, **flags)
                except InputError as error:
                    assert str(error) == 'agy_tui_session_busy'
                else:
                    raise AssertionError('并发重发取得第二个物理执行许可')
                finish_recovery.set()
                assert settle(resumed)[-1]['status'] == 'completed'
                assert [item[0] for item in prompts[before:]] == ['继续文本轮']
                assert ''.join(actors[-1].history.pages).count(original_input) == 1
                if index == 0:
                    assert ''.join(actors[-1].history.pages).count(old_tool_result) == 1
                try:
                    submit(case + 6, [row('继续文本轮')], **flags)
                except InputError as error:
                    assert str(error) == 'agy_tui_history_mismatch'
                else:
                    raise AssertionError('已恢复消息在缺少新前文时再次提交')
                visible = [*(prefix or confirmed_text), row('继续文本轮'), row('合成回复', 'model')]
                assert settle(submit(case + 7, [*visible, row('继续文本轮')], **flags))[-1]['status'] == 'completed'
                if index == 1:
                    stable = [*visible, row('继续文本轮'), row('合成回复', 'model'), row('已完成文本问题')]
                    assert settle(submit(400, stable, **flags))[-1]['status'] == 'completed'
                    text_waiting.clear()
                    second = submit(401, [*stable, row('合成回复', 'model'), row('方案 B')], **flags)
                    assert text_waiting.wait(3)
                    assert owner.cancel(second, 3, first_output_timeout=True)
                    assert settle(second)[-1]['status'] == 'cancelled'
                    before = len(prompts)
                    for number, replay in enumerate(('方案 A', '继续文本轮'), 402):
                        assert settle(submit(number, [row(replay)], **flags))[-1]['code'] == 'agy_tui_session_uncertain'
                    assert len(prompts) == before
                    assert settle(submit(404, [row('接着处理方案 B')], **flags))[-1]['status'] == 'completed'
                if index == 0:
                    read_tools = [{'functionDeclarations': [{'name': 'Read', 'parametersJsonSchema': {'type': 'object'}}]}]
                    read_input = [*visible, row('继续文本轮'), row('合成回复', 'model'), row('恢复后调用工具')]
                    tool_waiting.clear()
                    read_round = submit(case + 8, read_input, tools=read_tools, **flags)
                    assert tool_waiting.wait(3)
                    read_call = {'id': 'recovery-read', 'name': 'Read', 'args': {'file_path': 'synthetic.txt'}}
                    read_result = {'id': 'recovery-read', 'name': 'Read', 'response': {'result': '文本恢复后的工具结果'}}
                    read_history = [*read_input, {'role': 'model', 'parts': [{'text': '合成回复'}, {'functionCall': read_call}]},
                                    {'role': 'user', 'parts': [{'functionResponse': read_result}]}]
                    owner.finish_tools({'request_id': str(UUID(int=case+9)), 'previous_request_id': read_round,
                        'api_token_id': 3, 'body': {'contents': read_history}}, Event())
                    read_response = submit(case + 10, read_history, tools=read_tools,
                        previous_tool_attempt=read_round, previous_tool_revision=owner.revision, **flags)
                    assert settle(read_response)[-1]['status'] == 'completed'
                    assert delivered.pop() == read_result

            tools = [{'functionDeclarations': [{'name': 'Agent', 'parametersJsonSchema': {'type': 'object'}}]}]
            waiting = submit(7, [row('工具等待')], session='b' * 64, tools=tools)
            assert tool_waiting.wait(3)
            assert owner.cancel(waiting, 3)
            assert settle(waiting)[-1]['status'] == 'cancelled'
            assert actors[-1].closed

            tool_waiting.clear()
            original_policy = {**system_prompt.default_policy(), 'subagent_prompt': 'system'}
            changed_policy = {**original_policy, 'subagent_prompt': 'user_reminder'}
            system_fields = {'system': '本会话规则', 'system_prompt_policy': original_policy}
            first = submit(8, [row('回填超时')], session='c' * 64, tools=tools, **system_fields)
            assert tool_waiting.wait(3)
            assert actors[-1].system == '本会话规则\n\n' + SUBAGENT_INSTRUCTION
            call = {'name': 'Agent', 'id': 'native-call', 'args': {'prompt': '合成派工'}}
            result = {'id': 'native-call', 'name': 'Agent', 'response': {'content': '合成工具结果'}}
            history = [row('回填超时'), {'role': 'model', 'parts': [{'text': '合成回复'}, {'functionCall': call}]},
                       {'role': 'user', 'parts': [{'functionResponse': result}]}]
            owner.finish_tools({'request_id': str(UUID(int=20)), 'previous_request_id': first,
                'api_token_id': 3, 'body': {'contents': history}}, Event())
            handoff = {'previous_tool_attempt': first, 'previous_tool_revision': owner.revision}
            timed_out = submit(9, history, session='c' * 64, tools=tools, system='本会话规则',
                               system_prompt_policy=changed_policy, **handoff)
            continuation = settle(timed_out)[-1]
            assert continuation['status'] == 'cancelled'
            assert set(continuation['tui_diagnostic']) == {'native_model_step_ms', 'auto_compact_override'}
            original, = [item for item in events if item['request_id'] == first and item['type'] == 'job_finalized']
            assert original['status'] == 'completed'
            assert set(original['tui_diagnostic']) == {'prompt_written_ms', 'auto_compact_override'}
            assert delivered == [result] and actors[-1].closed
            try:
                submit(10, history, session='c' * 64, tools=tools, **handoff)
            except InputError as error:
                assert str(error) == 'agy_tui_history_unverified'
            else:
                raise AssertionError('已退出原轮被再次认领')
            changed = [{**result, 'response': {'content': '被替换的工具结果'}}]
            wrong = [*history[:-1], {'parts': [{'functionResponse': changed[0]}]}, row('继续')]
            assert settle(submit(11, wrong, session='c' * 64, **system_fields))[-1]['code'] == 'agy_tui_history_mismatch'
            flags = {'session': 'c' * 64, 'tui_tool_followup': True, 'messages_history': True,
                     'system': '本会话规则', 'system_prompt_policy': changed_policy}
            for n, contents, overrides in ((32, wrong, {}), (33, [*history, row('继续')], {'session': '0' * 64})):
                try:
                    submit(n, contents, **{**flags, **overrides})
                except InputError as error:
                    assert str(error) in ('agy_tui_history_mismatch', 'agy_tui_history_unverified')
                else:
                    raise AssertionError('追问缺少同批次的退出证明')
            continued = [*history[:2], {'role': 'user', 'parts': [*history[-1]['parts'], {'text': '继续'}]}]
            assert settle(submit(12, continued, **flags))[-1]['status'] == 'completed'
            assert prompts[-1][0] == '继续'
            assert len(delivered) == 1 and actors[-1].history

            owner.config['max_workers'] = 2
            initial = [row('早期主问题'), row('早期主回复', 'model'), row('已有主问题')]
            assert settle(submit(13, initial, session='d' * 64, messages_history=True,
                                 **system_fields))[-1]['status'] == 'completed'
            main_scope, main = next(reversed(owner.idle.items()))
            state = owner.sessions / main_scope / 'session.json'
            checkpoint = state.read_bytes()
            assert json.loads(checkpoint)['effective_subagent_prompt'] == 'system'
            public = [*initial, row('合成回复', 'model')]
            auxiliary = ('The user stepped away and is coming back. Recap in under 40 words, 1-2 plain sentences, '
                         'no markdown. Lead with the overall goal and current task, then the one next action. '
                         'Skip root-cause narrative, fix internals, secondary to-dos, and em-dash tangents.')
            assert settle(submit(14, [*public, row(auxiliary)], session='d' * 64, messages_history=True))[-1]['status'] == 'completed'
            assert state.read_bytes() == checkpoint and actors[-1].closed and actors[-1].home != main.actor.home
            title = ("<session>\n合成记录\n</session>\n\nWrite the title in the predominant language of the session "
                     "— a stray word or code token in another language doesn't change it, and neither does the English of these instructions.")
            instruction = '合成标题指令'
            title_parts = [{'text': supervisor.CLAUDE_IDENTITY}, {'text': instruction}]
            titled_value = {'body': {'contents': [row(title)], 'systemInstruction': {'parts': title_parts}},
                            'tool_definitions': []}
            with patch.object(supervisor, 'TITLE_SYSTEM_SHA', sha256(instruction.encode()).hexdigest()):
                assert supervisor._messages_auxiliary(titled_value, title) == 'title'
                title_parts.insert(0, {'text': 'x-anthropic-billing-header: cc_version=2.1.311.abc;'})
                assert supervisor._messages_auxiliary(titled_value, title) == 'title'
                title_parts[1] = {'text': '普通系统身份'}
                assert supervisor._messages_auxiliary(titled_value, title) is None
            policy = {**system_prompt.default_policy(), 'use_native_defaults': True}
            titled = submit(15, [row(title)], session='d' * 64, model='gemini-3.8-flash-high', system_prompt_policy=policy)
            assert settle(titled)[-1]['status'] == 'completed'
            assert state.read_bytes() == checkpoint and actors[-1].closed and actors[-1].home != main.actor.home
            suggestion = '[SUGGESTION MODE: 合成的完整建议请求]'
            with patch.object(supervisor, 'SUGGESTION_SHA', sha256(suggestion.encode()).hexdigest()):
                proposed = submit(16, [*public, row(suggestion)], session='d' * 64, messages_history=True)
                assert settle(proposed)[-1]['status'] == 'completed'
                assert state.read_bytes() == checkpoint and actors[-1].closed and actors[-1].home != main.actor.home
                resumed = submit(17, [*public, row('[SUGGESTION MODE: 用户自己的问题]')], session='d' * 64,
                                 messages_history=True, system='本会话规则', system_prompt_policy=changed_policy)
                replays = settle(resumed)
                assert replays[-1]['status'] == 'completed'
                assert state.read_bytes() != checkpoint
                report, = [item['event']['system_prompt_policy'] for item in replays
                           if 'system_prompt_policy' in item.get('event', {})]
                assert (report['subagent_prompt'], report['subagent_prompt_applied']) == ('user_reminder', 'system')
                assert json.loads(state.read_bytes())['effective_subagent_prompt'] == 'system'
            assert owner.idle[main_scope].actor is main.actor

            title_policy = {**system_prompt.default_policy(), 'progress_prompt': 'system', 'subagent_prompt': 'system'}
            legacy_titles = (
                ('Please write a 5-10 word title for the following conversation: 合成记录', '普通系统提示'),
                ('合成主题', 'Analyze if this message indicates a new conversation topic. If it does, extract a 2-3 word title.'),
            )
            for number, (question, instruction) in enumerate(legacy_titles, 60):
                legacy_title = submit(number, [row(question)], session=None, messages_history=True,
                                      system=instruction, system_prompt_policy=title_policy)
                assert settle(legacy_title)[-1]['status'] == 'completed'
                assert actors[-1].closed and actors[-1].system == (instruction or '')
            plain = submit(62, [row(legacy_titles[0][0])], session='5' * 64, messages_history=True,
                           system=legacy_titles[0][1], system_prompt_policy=title_policy)
            assert settle(plain)[-1]['status'] == 'completed'
            assert actors[-1].system == '\n\n'.join((legacy_titles[0][1], PROGRESS_INSTRUCTION, SUBAGENT_INSTRUCTION))
            fresh = submit(630, [row('开启新会话')], session=None, system='本会话规则',
                           system_prompt_policy=changed_policy)
            assert settle(fresh)[-1]['status'] == 'completed'
            assert SUBAGENT_INSTRUCTION in prompts[-1][0] and SUBAGENT_INSTRUCTION not in actors[-1].system

            owner.config['max_workers'] = 1
            # 清空此前的空闲进程，让这一段只占用一个物理位。
            for item in list(owner.idle.values()):
                item.actor.close()
            owner.idle.clear()
            tool_waiting.clear()
            parent = submit(21, history[:1], session='e' * 64, tools=tools, messages_history=True)
            assert tool_waiting.wait(3) and owner.running == 1
            assert events[-1]['event']['native_tui_tool_parkable'] is True
            parked = {'request_id': str(UUID(int=40)), 'previous_request_id': parent, 'api_token_id': 3,
                      'body': {'tuiPark': True}}
            owner.finish_tools({**parked, 'api_token_id': 4}, Event())
            assert events[-1]['type'] == 'control_error' and owner.running == 1
            owner.finish_tools(parked, Event())
            proof = settle(parent)[-1]
            assert proof['status'] == 'completed' and proof['history_closed']['request_id'] == parent
            assert actors[-1].closed and owner.status()['tool_waiting'] == 0

            tool_waiting.clear()
            child_tools = [{'functionDeclarations': [{'name': 'SubagentHandback', 'parametersJsonSchema': {'type': 'object'}}]}]
            child = submit(22, [row('子轮交接')], session='f' * 64, tools=child_tools, messages_history=True)
            assert tool_waiting.wait(3) and owner.running == 1
            assert events[-1]['event']['native_tui_tool_parkable'] is True
            owner.finish_tools({**parked, 'request_id': str(UUID(int=41)), 'previous_request_id': child}, Event())
            assert settle(child)[-1]['history_closed']['request_id'] == child
            assert owner.status()['workers'] == 0 and owner.status()['tool_waiting'] == 0

            for n, invalid_history, sid, expected in (
                (23, history, '0' * 64, 'gemini_pending_results_mismatch'),
                (24, [row('其它父轮问题'), *history[1:]], 'e' * 64, 'gemini_pending_history_mismatch'),
                (25, [*history[:2], {'role': 'user', 'parts': [{'functionResponse': {**result, 'id': 'child-result'}}]}],
                 'e' * 64, 'gemini_pending_results_mismatch'),
            ):
                try:
                    submit(n, invalid_history, session=sid, tools=tools, messages_history=True)
                except InputError as error:
                    assert str(error) == expected, str(error)
                else:
                    raise AssertionError('来源不符的结果进入了模型')
            completed = submit(26, history, session='e' * 64, tools=tools, messages_history=True)
            assert settle(completed)[-1]['status'] == 'completed'
            assert actors[-1].history and '合成工具结果' in ''.join(actors[-1].history.pages)
            assert delivered == [result], '冷恢复只读导入结果，不调用已经退出的工具信箱'
            try:
                submit(27, history, session='e' * 64, tools=tools, messages_history=True)
            except InputError as error:
                assert str(error) == 'gemini_pending_results_mismatch'
            else:
                raise AssertionError('已恢复的原批次被重复提交')

            tool_waiting.clear()
            bash = {'id': 'bash-call', 'name': 'Bash', 'args': {'command': 'printf synthetic'}}
            bash_tools = [{'functionDeclarations': [{'name': 'Bash', 'parametersJsonSchema': {'type': 'object'}}]}]
            bash_input = [row('普通工具等待')]
            bash_history = [*bash_input, {'role': 'model', 'parts': [{'text': '合成回复'}, {'functionCall': bash}]},
                            {'role': 'user', 'parts': [{'functionResponse': {'id': bash['id'], 'name': bash['name'],
                                                             'response': {'result': '合成工具回执'}}}]}]
            hot = submit(34, bash_input, session='1' * 64, tools=bash_tools, messages_history=True)
            assert tool_waiting.wait(3)
            assert events[-1]['event']['native_tui_tool_can_park'] is True
            assert events[-1]['event']['native_tui_tool_parkable'] is False
            assert events[-1]['event']['native_tui_tool_client_args'] is True
            rotated = submit(35, [row('其它会话使用新代')], session='2' * 64, generation=2)
            owner.finish_tools({**parked, 'request_id': str(UUID(int=42)), 'previous_request_id': hot,
                                'body': {'contents': bash_history}}, Event())
            hot_binding = {'previous_tool_attempt': hot, 'previous_tool_revision': owner.revision}
            try:
                submit(36, bash_history, session='1' * 64, tools=bash_tools, generation=2, **hot_binding)
            except InputError as error:
                assert str(error) == 'tool_continuation_identity'
            else:
                raise AssertionError('新代抢占了仍有效的原生工具作业')
            hot_next = submit(37, bash_history, session='1' * 64, tools=bash_tools, **hot_binding)
            with owner.condition:
                assert owner.condition.wait_for(lambda: hot_next in owner.finished and rotated in owner.finished, timeout=3)
            assert len(delivered) == 2
            assert [item['credential_generation'] for item in events if item.get('request_id') == hot_next
                    and item.get('event', {}).get('type') == 'tool_results_delivered'] == [1]

            tool_waiting.clear()
            cold = submit(38, bash_input, session='3' * 64, tools=bash_tools, generation=2, messages_history=True)
            assert tool_waiting.wait(3)
            owner.finish_tools({**parked, 'request_id': str(UUID(int=43)), 'previous_request_id': cold}, Event())
            assert settle(cold)[-1]['history_closed']['request_id'] == cold
            png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgZGIGAAAOAAfXb+R4AAAAAElFTkSuQmCC'
            suffix = [{'text': '有一个 env'}, {'inlineData': {'mimeType': 'image/png', 'data': png}},
                      {'text': 'UserPromptSubmit hook additional context: 合成补充'}]
            continuation = [*bash_history[:2], {'role': 'user', 'parts': [*bash_history[-1]['parts'], *suffix]}]
            next_request = submit(39, continuation, session='3' * 64, tools=bash_tools, generation=3, messages_history=True)
            assert settle(next_request)[-1]['status'] == 'completed'
            assert '有一个 env' in prompts[-1][0] and '合成补充' in prompts[-1][0] and prompts[-1][1]
            assert '合成工具回执' in ''.join(actors[-1].history.pages) and len(delivered) == 2

            owner.config['max_workers'] = 2
            upgrade_index = '9' * 64
            first_text = [row('无工具旧轮')]
            assert settle(submit(50, first_text, session=upgrade_index, generation=3))[-1]['status'] == 'completed'
            scope, retained = next(reversed(owner.idle.items()))
            path = owner.sessions / scope / 'session.json'
            legacy = json.loads(path.read_bytes())
            assert legacy.pop('inherit_mcp') is False and legacy['structured_history'] is False
            atomic_json(path, legacy)
            supplied = [*first_text, row('经内置工具后交付的旧答复', 'model')]
            system = '迁移后原生会话使用当前系统指令。'
            system_policy = system_prompt.default_policy()
            with patch.object(supervisor.tui_caller_tools, 'session_mcp_capability', return_value=False) as probe:
                failed_start = submit(51, [*supplied, row('新工作区在提交前失败')], session=upgrade_index,
                                      tools=bash_tools, generation=3)
                rejected = settle(failed_start)
                assert [item['event']['type'] for item in rejected[:-1]] == ['worker_acquired', 'capture_status']
                assert rejected[-1]['type'] == 'rejected' and rejected[-1]['before_send'] is True
                assert rejected[-1]['credential_generation'] == 3 and json.loads(path.read_bytes()) == legacy
                assert retained.actor.closed
                upgraded = submit(52, [*supplied, row('新会话保留调用方历史')], session=upgrade_index,
                                  tools=bash_tools, generation=3, system=system, system_prompt_policy=system_policy)
                assert settle(upgraded)[-1]['status'] == 'completed'
                assert probe.call_count == 2
                assert probe.call_args.args == (path.parent / 'home', legacy['session'], legacy['step'],
                                                supervisor.interactive.AGENT_NAME)
            migrated = owner.idle[scope].actor
            checkpoint = json.loads(path.read_bytes())
            assert migrated.previous is None and migrated.home != retained.actor.home
            assert system in migrated.system and checkpoint['agent_system_sha256'] != legacy['agent_system_sha256']
            assert '经内置工具后交付的旧答复' in ''.join(migrated.history.pages)
            assert checkpoint['session'] != legacy['session'] and checkpoint['inherit_mcp'] is True
            resumed = submit(53, [*supplied, row('新会话保留调用方历史'), row('合成回复', 'model'), row('带工具热续')],
                             session=upgrade_index, tools=bash_tools, generation=3,
                             system=system, system_prompt_policy=system_policy)
            assert settle(resumed)[-1]['status'] == 'completed' and owner.idle[scope].actor is migrated

            recover_index = '8' * 64
            assert settle(submit(54, [row('无工具已保存的旧轮')], session=recover_index, generation=3))[-1]['status'] == 'completed'
            recover_scope, recover_old = next(reversed(owner.idle.items()))
            assert settle(submit(55, [row('只发当前输入也能新增工具')], session=recover_index,
                                 tools=bash_tools, generation=3))[-1]['status'] == 'completed'
            recovered = owner.idle[recover_scope].actor
            assert recovered.previous is None and recover_old.actor.closed
            assert '无工具已保存的旧轮' in ''.join(recovered.history.pages)

            fallback_index = '7' * 64
            assert settle(submit(56, [row('旧公开历史缺失')], session=fallback_index, generation=3))[-1]['status'] == 'completed'
            fallback_scope, old_actor = next(reversed(owner.idle.items()))
            path = owner.sessions / fallback_scope / 'session.json'
            original_checkpoint = path.read_bytes()
            workers = len(actors)
            restore_error = InputError('agy_tui_history_unverified', field='/body/contents')
            with patch.object(supervisor, '_restore_visible_history', side_effect=restore_error):
                fallback = submit(57, [row('只补发当前问题')], session=fallback_index, tools=bash_tools, generation=3)
                assert settle(fallback)[-1]['code'] == 'agy_tui_history_unverified'
            with patch.object(supervisor.interactive, 'CLIENT_HISTORY', False):
                fallback = submit(58, [*supplied, row('缺少导入能力')], session=fallback_index,
                                  tools=bash_tools, generation=3)
                assert settle(fallback)[-1]['code'] == 'agy_tui_external_history_unsupported'
            known_prefix = [row('旧公开历史缺失'), row('x' * supervisor.tui_history.NATIVE_USER_BYTES, 'model')]
            fallback = submit(59, [*known_prefix, row('原工具范围限制读页')], session=fallback_index,
                              tools=bash_tools, generation=3,
                              tool_config={'functionCallingConfig': {'allowedFunctionNames': ['Bash']}})
            refusal = settle(fallback)[-1]
            assert refusal['code'] == 'agy_tui_input_unsupported' and refusal['input_code'] == 'agy_tui_history_reader_required'
            assert refusal['input_field'] == '/body/toolConfig/functionCallingConfig'
            assert path.read_bytes() == original_checkpoint and len(actors) == workers and not old_actor.actor.closed
            assert not (path.parent / 'workspaces').exists()
            bare = json.loads(original_checkpoint)
            del bare['visible_history'], bare['history_key']
            atomic_json(path, bare)
            before = path.read_bytes()
            fallback = submit(63, [row('旧检查点仅保存原生坐标')], session=fallback_index, tools=bash_tools, generation=3)
            assert settle(fallback)[-1]['code'] == 'agy_tui_visible_history_required'
            assert path.read_bytes() == before and len(actors) == workers and not old_actor.actor.closed

            for index, evidence in enumerate((True, None), 64):
                enabled_session = f'{index:02x}' * 32
                first = submit(index, [row('旧会话已启用工具')], session=enabled_session, tools=bash_tools, generation=3)
                assert settle(first)[-1]['status'] == 'completed'
                enabled_scope, retained = next(reversed(owner.idle.items()))
                path = owner.sessions / enabled_scope / 'session.json'
                previous = json.loads(path.read_bytes())
                assert previous.pop('inherit_mcp') is True
                atomic_json(path, previous)
                retained.actor.inherit_mcp = None
                with patch.object(supervisor.tui_caller_tools, 'session_mcp_capability', return_value=evidence) as probe:
                    again = submit(index + 10, [row('继续同一工具会话')], session=enabled_session,
                                   tools=bash_tools, generation=3)
                    assert settle(again)[-1]['status'] == 'completed'
                    assert owner.idle[enabled_scope].actor is retained.actor
                    assert json.loads(path.read_bytes()).get('inherit_mcp') == evidence
                    probe.assert_called_once()

            recovering = '6' * 64
            old_policy = {**system_policy, 'progress_prompt': 'off'}
            new_policy = {**system_policy, 'progress_prompt': 'system'}
            original_prompt = [row('系统模式切换前的首轮')]
            common = {'session': recovering, 'generation': 3, 'system': system}
            assert settle(submit(76, original_prompt, **common, system_prompt_policy=old_policy))[-1]['status'] == 'completed'
            scope, _ = next(reversed(owner.idle.items()))
            path = owner.sessions / scope / 'session.json'
            previous = json.loads(path.read_bytes())
            prefix = [*original_prompt, row('合成回复', 'model')]
            failed_contents = [*prefix, row('升级后提交超时')]
            upgrade = {**common, 'tools': bash_tools, 'system_prompt_policy': new_policy}
            failure = settle(submit(77, failed_contents, **upgrade))
            assert failure[-1]['status'] == 'error'
            assert any(item.get('event', {}).get('code') == 'request_deadline_exceeded' for item in failure)
            stopped = json.loads(path.read_bytes())
            assert stopped['phase'] == 'empty' and stopped['stop_history_key'] == previous['history_key']
            assert stopped['agent_system_sha256'] == sha256(actors[-1].system.encode()).hexdigest()
            assert stopped['agent_system_sha256'] != previous['agent_system_sha256']
            assert stopped['effective_progress_prompt'] == 'system'
            try:
                submit(78, failed_contents, **upgrade)
            except InputError as error:
                assert str(error) == 'agy_tui_session_uncertain'
            else:
                raise AssertionError('可能已经提交的升级问题被再次投给模型')
            followup = submit(79, [*prefix, row('超时后提出新的问题')], **upgrade)
            assert settle(followup)[-1]['status'] == 'completed'

            tool_deliveries = len(delivered)
            pending_session = 'cd' * 32
            identity = [binding[key] for key in ('account_id', 'environment_id', 'environment_generation')]
            pending_scope = sha256(json.dumps([*identity, 3, pending_session]).encode()).hexdigest()
            folder = supervisor.private_dir(owner.sessions / pending_scope)
            old_prompt = sha256('继续'.encode()).hexdigest()
            pending = {'phase': 'active', 'model': 'gemini-3.8-flash-low',
                       'request_id': str(UUID(int=144)), 'prompt_sha256': old_prompt, 'workspace': 'c' * 32}
            atomic_json(folder / 'session.json', pending)
            recovery = {'session': pending_session, 'generation': 3, 'messages_history': True, 'tui_tool_followup': True}
            try:
                submit(145, continued, **recovery)
            except InputError as error:
                assert str(error) == 'agy_tui_session_uncertain'
            else:
                raise AssertionError('缺少受信旧结果证明的追问进入模型')
            assert supervisor.read_private(folder / 'session.json') == pending
            recovered = submit(146, continued, **recovery, tui_tool_history_verified=True)
            assert settle(recovered)[-1]['status'] == 'completed' and prompts[-1][0] == '继续'
            assert '合成工具结果' in ''.join(actors[-1].history.pages)
            assert supervisor.read_private(folder / 'unresolved' / (old_prompt + '.json')) == pending
            ready = supervisor.read_private(folder / 'session.json')
            assert ready['phase'] == 'ready' and ready['workspace'] != pending['workspace']
            assert len(delivered) == tool_deliveries
            owner.close()
            owner = supervisor.TuiSupervisor(config)
            owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
            assert settle(submit(147, continued, **{**recovery, 'session': 'ab' * 32},
                                 tui_tool_history_verified=True))[-1]['status'] == 'completed'

            try:
                submit(152, [row('继续')], session=pending_session, generation=3, messages_history=True)
            except InputError as error:
                assert str(error) == 'agy_tui_session_uncertain'
            else:
                raise AssertionError('恢复后的会话重新提交了待核对的旧问题')
            public = [*continued, row('合成回复', 'model')]
            repeated = [*public, row('继续')]
            assert settle(submit(148, repeated, session=pending_session, generation=3,
                                 messages_history=True))[-1]['status'] == 'completed'
            read_tools = [{'functionDeclarations': [{'name': 'Read', 'parametersJsonSchema': {'type': 'object'}}]}]
            read_input = [*repeated, row('合成回复', 'model'), row('恢复后调用工具')]
            tool_waiting.clear()
            read_round = submit(149, read_input, session=pending_session, generation=3,
                                tools=read_tools, messages_history=True)
            assert tool_waiting.wait(3)
            read_call = {'id': 'recovery-read', 'name': 'Read', 'args': {'file_path': 'synthetic.txt'}}
            read_result = {'id': 'recovery-read', 'name': 'Read', 'response': {'result': '新工具结果'}}
            read_history = [*read_input, {'role': 'model', 'parts': [{'text': '合成回复'}, {'functionCall': read_call}]},
                            {'role': 'user', 'parts': [{'functionResponse': read_result}]}]
            owner.finish_tools({'request_id': str(UUID(int=150)), 'previous_request_id': read_round,
                'api_token_id': 3, 'body': {'contents': read_history}}, Event())
            read_response = submit(151, read_history, session=pending_session, generation=3, tools=read_tools,
                messages_history=True, previous_tool_attempt=read_round, previous_tool_revision=owner.revision)
            assert settle(read_response)[-1]['status'] == 'completed'
            assert delivered[-1] == read_result and len(delivered) == tool_deliveries + 1
            assert supervisor.read_private(folder / 'unresolved' / (old_prompt + '.json')) == pending

            def park_bash(number, session):
                '''生成并真实收口待回填的合成原轮。@param number 原编号。@param session 公开会话。@return 同会话参数。'''
                flags = {'session': session, 'tools': bash_tools, 'generation': 3, 'messages_history': True}
                tool_waiting.clear()
                origin = submit(number, bash_input, **flags)
                assert tool_waiting.wait(3)
                owner.finish_tools({**parked, 'request_id': str(UUID(int=number + 1)),
                                    'previous_request_id': origin}, Event())
                assert settle(origin)[-1]['history_closed']['request_id'] == origin
                return flags

            regular_ask = Actor.ask
            cold_written = Event()
            def cold_wait(actor, prompt, until, cancelled, *, before_write, **options):
                if prompt != '根据本轮已提供的工具结果继续完成原任务。':
                    return regular_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
                assert actor.history and actor.previous is None
                before_write()
                options['diagnostic'].observe('prompt_written_ms')
                cold_written.set()
                assert cancelled.wait(3)
                raise InputError('request_cancelled')

            def checkpoint(session):
                public_scope = sha256(json.dumps([*identity, 3, session]).encode()).hexdigest()
                return owner.sessions / public_scope / 'session.json'

            tool_deliveries = len(delivered)
            verified = park_bash(220, 'ac' * 32)
            with patch.object(Actor, 'ask', cold_wait):
                pending_cold = submit(222, bash_history, **verified)
                assert cold_written.wait(3)
                assert owner.cancel(pending_cold, 3, first_output_timeout=True)
                assert settle(pending_cold)[-1]['status'] == 'cancelled'
                assert actors[-1].closed
            stopped_path = checkpoint(verified['session'])
            stopped = supervisor.read_private(stopped_path)
            assert stopped['phase'] == 'empty' and stopped['stop_history_key'] == supervisor._history_key(bash_history)
            assert supervisor._restore_visible_history(stopped_path.parent, stopped['visible_history'],
                                                       stopped['stop_history_key']) == bash_history
            try:
                submit(223, bash_history, **verified)
            except InputError as error:
                assert str(error) == 'agy_tui_session_uncertain'
            else:
                raise AssertionError('已超时的原工具回填重新提交')
            normal = submit(224, [*bash_history, row('超时后继续')], **verified)
            assert settle(normal)[-1]['status'] == 'completed'

            # 写入原厂之前的取消：网关首输出超时不留取消回执，同文重试照常执行；用户取消仍按原回执拦截。
            presubmit = Event()
            def presubmit_wait(actor, prompt, until, cancelled, *, before_write, **options):
                if prompt != '提交前超时的问题':
                    return regular_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
                presubmit.set()
                assert cancelled.wait(3)
                raise InputError('request_cancelled')

            for number, session, timeout in ((226, 'd7' * 32, True), (228, 'd8' * 32, False)):
                flags = {'session': session, 'generation': 3, 'messages_history': True}
                presubmit.clear()
                with patch.object(Actor, 'ask', presubmit_wait):
                    pending = submit(number, [row('提交前超时的问题')], **flags)
                    assert presubmit.wait(3)
                    assert owner.cancel(pending, 3, first_output_timeout=timeout)
                    assert any(item.get('before_send') for item in settle(pending))
                if timeout:
                    assert settle(submit(number + 1, [row('提交前超时的问题')], **flags))[-1]['status'] == 'completed'
                    continue
                try:
                    submit(number + 1, [row('提交前超时的问题')], **flags)
                except InputError as error:
                    assert str(error) == 'agy_tui_turn_cancelled'
                else:
                    raise AssertionError('用户取消的原问题没有按取消回执拦截')

            # 受管刷新送来到期更晚的新代次时，有会话作用域的工具轮（含不可停放的 WebSearch）等待截止跟随新快照；
            # 匿名无会话轮或未启用受管刷新时仍以原快照为准。
            def tool_wait_expiry(number, session):
                flags = park_bash(number, session)
                pending = [item['event'] for item in events if item.get('request_id') == str(UUID(int=number))
                           and item.get('event', {}).get('native_tool_pending')][-1]
                parked_tool = supervisor.read_private(checkpoint(flags['session']))['parked_tool']
                assert parked_tool['expires_at_ms'] == pending['tool_wait_expires_at_ms']
                return pending['tool_wait_expires_at_ms']

            original_expiry, later = now + 60000, now + 30 * 60 * 1000
            prior_refresh, relay = owner.refresh_snapshot, owner.relay
            assert relay is not None
            owner.refresh_snapshot = {'account_id': 14, 'credential_generation': 9, 'access_token': 'synthetic-token-9',
                                      'expires_at': later, 'email': 'agent@example.invalid'}
            try:
                assert tool_wait_expiry(240, 'd9' * 32) == later
                # 带会话作用域的 Gemini（messages_history=False）同样可停放并随受管刷新延续；无会话匿名轮才不可停放。
                tool_waiting.clear()
                scoped_gemini = submit(245, bash_input, session='dc' * 32, tools=bash_tools, generation=3,
                                       messages_history=False)
                assert tool_waiting.wait(3)
                scoped_gemini_pending = [item['event'] for item in events if item.get('request_id') == scoped_gemini
                                         and item.get('event', {}).get('native_tool_pending')][-1]
                assert scoped_gemini_pending['native_tui_tool_can_park'] is True
                assert scoped_gemini_pending['native_tui_credential_relay'] is True
                assert scoped_gemini_pending['tool_wait_expires_at_ms'] == later
                assert owner.cancel(scoped_gemini, 3)
                assert settle(scoped_gemini)[-1]['status'] == 'cancelled'
                # 有会话作用域的 WebSearch 虽不可停放，但启用受管刷新时仍应跟随新快照延续等待截止与热续轮能力，
                # 防止长会话跨原启动快照到期点发出 WebSearch 时向网关上报已过期的 tool_wait_expires_at_ms。
                websearch_tools = [{'functionDeclarations': [{'name': 'WebSearch', 'parametersJsonSchema': {'type': 'object'}}]}]
                tool_waiting.clear()
                scoped_websearch = submit(246, [row('联网搜索工具等待')], session='dd' * 32, tools=websearch_tools,
                                          generation=3, messages_history=True)
                assert tool_waiting.wait(3)
                scoped_websearch_pending = [item['event'] for item in events if item.get('request_id') == scoped_websearch
                                            and item.get('event', {}).get('native_tool_pending')][-1]
                assert scoped_websearch_pending['native_tui_tool_can_park'] is False
                assert scoped_websearch_pending['native_tui_credential_relay'] is True
                assert scoped_websearch_pending['tool_wait_expires_at_ms'] == later
                assert owner.cancel(scoped_websearch, 3)
                assert settle(scoped_websearch)[-1]['status'] == 'cancelled'
                tool_waiting.clear()
                unparkable = submit(244, bash_input, session=None, tools=bash_tools, generation=3,
                                    messages_history=False)
                assert tool_waiting.wait(3)
                unparkable_pending = [item['event'] for item in events if item.get('request_id') == unparkable
                                      and item.get('event', {}).get('native_tool_pending')][-1]
                assert not unparkable_pending['native_tui_tool_can_park']
                assert 'native_tui_credential_relay' not in unparkable_pending
                assert unparkable_pending['tool_wait_expires_at_ms'] == original_expiry
                assert owner.cancel(unparkable, 3)
                assert settle(unparkable)[-1]['status'] == 'cancelled'
                owner.relay = None
                assert tool_wait_expiry(242, 'da' * 32) == original_expiry
            finally:
                owner.refresh_snapshot, owner.relay = prior_refresh, relay

            # 旧版取消后仍留有 active。独立工作区能在旧作业仍占一个物理名额时导入压缩历史。
            owner.config['max_workers'] = 2
            shared = park_bash(230, 'ae' * 32)
            cold_written.clear()
            with patch.object(Actor, 'ask', cold_wait):
                old = submit(232, bash_history, **shared)
                assert cold_written.wait(3)
                original_state = checkpoint(shared['session'])
                original_active = original_state.read_bytes()
                assert json.loads(original_active)['phase'] == 'active'
                compacted = [row('压缩后的已知前文'), *bash_history[1:], row('继续')]
                independent = submit(233, compacted, **shared, tui_history_fork=True)
                with owner.condition:
                    assert owner.condition.wait_for(lambda: independent in owner.finished, timeout=3)
                    assert old in owner.jobs and owner.running == 1
                assert [item for item in events if item.get('request_id') == independent][-1]['status'] == 'completed'
                assert original_state.read_bytes() == original_active
                branch = actors[-1]
                assert branch.history and ''.join(branch.history.pages).count('合成工具回执') == 1
                assert len(delivered) == tool_deliveries
                assert owner.cancel(old, 3)
                assert settle(old)[-1]['status'] == 'cancelled'
                assert supervisor.read_private(original_state)['phase'] == 'empty'
                original_checkpoint = original_state.read_bytes()

            live_text, release_text = Event(), Event()
            def hold_text(actor, prompt, until, cancelled, *, before_write, **options):
                if prompt != '合成的在途文本':
                    return regular_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
                before_write()
                live_text.set()
                assert release_text.wait(3)
                raise InputError('request_cancelled')

            text_flags = {'session': 'ba' * 32, 'generation': 3, 'messages_history': True}
            old_text = [*confirmed, row('合成的在途文本')]
            new_text = [*confirmed, row('同窗口独立文本')]
            with patch.object(Actor, 'ask', hold_text):
                occupied = submit(260, old_text, **text_flags)
                try:
                    assert live_text.wait(3)
                    for number, contents, independent in [(261, old_text, False), (262, new_text, True)]:
                        try:
                            submit(number, contents, **text_flags)
                        except InputError as error:
                            assert str(error) == 'agy_tui_session_busy'
                            assert bool(supervisor.tui_rejections.public_fields(error)) is independent
                        else:
                            raise AssertionError('原工作区仍被占用')
                    text_branch = submit(263, new_text, **text_flags, tui_history_fork=True)
                    with owner.condition:
                        assert owner.condition.wait_for(lambda: text_branch in owner.finished, timeout=3)
                        assert occupied in owner.jobs
                    assert [item for item in events if item.get('request_id') == text_branch][-1]['status'] == 'completed'
                finally:
                    owner.cancel(occupied, 3)
                    release_text.set()
                assert settle(occupied)[-1]['status'] == 'cancelled'

            owner.close()
            owner = supervisor.TuiSupervisor(config)
            owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
            try:
                submit(234, [row('无前文请求')], **shared, tui_history_fork=True)
            except InputError as error:
                assert str(error) == 'agy_tui_history_unverified'
            else:
                raise AssertionError('缺少历史的独立生成进入工作区')

            new_input = [*compacted, row('合成回复', 'model'), row('恢复后调用工具')]
            new_tools = {**shared, 'tools': read_tools}
            tool_waiting.clear()
            tool = submit(235, new_input, **new_tools)
            assert tool_waiting.wait(3)
            assert actors[-1].home == branch.home and actors[-1].previous is not None
            next_history = [*new_input, {'role': 'model', 'parts': [
                {'text': '合成回复'}, {'functionCall': read_call}]},
                {'role': 'user', 'parts': [{'functionResponse': read_result}]}]
            owner.finish_tools({'request_id': str(UUID(int=236)), 'previous_request_id': tool,
                                'api_token_id': 3, 'body': {'contents': next_history}}, Event())
            handoff = {'previous_tool_attempt': tool, 'previous_tool_revision': owner.revision}
            try:
                submit(237, next_history, **{**new_tools, 'session': 'af' * 32}, **handoff)
            except InputError as error:
                assert str(error) == 'tool_continuation_identity'
            else:
                raise AssertionError('其它窗口认领了新工具')
            answer = submit(238, next_history, **new_tools, **handoff)
            assert settle(answer)[-1]['status'] == 'completed'
            assert len(delivered) == tool_deliveries + 1 and delivered[-1] == read_result
            following = [*next_history, row('恢复后工具完成', 'model'), row('继续')]
            assert settle(submit(239, following, **new_tools))[-1]['status'] == 'completed'
            assert actors[-1].home == branch.home and original_state.read_bytes() == original_checkpoint

            expired = park_bash(240, 'ce' * 32)
            expired_path = checkpoint(expired['session'])
            archived = supervisor.read_private(expired_path)
            archived['parked_tool']['expires_at_ms'] = 0
            atomic_json(expired_path, archived)
            try:
                submit(242, bash_history, **expired)
            except InputError as error:
                assert supervisor.tui_rejections.public_fields(error) == {'tui_history_fork_allowed': True}
            else:
                raise AssertionError('过期工具回执进入原轮')
            allowed = submit(243, [*bash_history, row('回执到期后的新问题')], **expired, tui_history_fork=True)
            assert settle(allowed)[-1]['status'] == 'completed'
            assert supervisor.read_private(expired_path) == archived and len(delivered) == tool_deliveries + 1

            # 客户端回写历史时补全工具声明的默认参数。停放回执按原 ID 与名称核对，原工具结果只交付一次。
            filled = park_bash(270, 'cf' * 32)
            filled_call = {**bash, 'args': {**bash['args'], 'run_in_background': False}}
            filled_history = [bash_history[0], {'role': 'model', 'parts': [{'text': '合成回复'}, {'functionCall': filled_call}]},
                              bash_history[2]]
            renamed = [filled_history[0], {'role': 'model', 'parts': [{'text': '合成回复'},
                       {'functionCall': {**filled_call, 'name': 'Write'}}]}, bash_history[2]]
            try:
                submit(272, renamed, **filled)
            except InputError as error:
                assert str(error) == 'gemini_pending_call_mismatch'
            else:
                raise AssertionError('改名的调用接回了原工具轮')
            accepted = submit(273, filled_history, **filled)
            assert settle(accepted)[-1]['status'] == 'completed'
            # 停放回执走冷导入，原结果随历史进入新进程一次，不再经原进程回填。
            assert len(delivered) == tool_deliveries + 1
            assert ''.join(actors[-1].history.pages).count('合成工具回执') == 1

            for offset, (failure, status, canonical) in enumerate((
                    ('合成进程异常', None, None),
                    ('合成限流', 429, 'RESOURCE_EXHAUSTED'),
                    ('合成服务失败', 503, 'UNAVAILABLE'))):
                session = format(240 + offset, '064x')
                settings = {'session': session, 'generation': 3, 'tools': bash_tools, 'messages_history': True}
                tool_waiting.clear()
                initial = submit(250 + offset * 2, bash_input, **settings)
                assert tool_waiting.wait(3)
                result = {**bash_history[-1]['parts'][0]['functionResponse'], 'response': {'result': failure}}
                history = [*bash_history[:-1], {'role': 'user', 'parts': [{'functionResponse': result}]}]
                owner.finish_tools({'request_id': str(UUID(int=300 + offset)), 'previous_request_id': initial,
                                    'api_token_id': 3, 'body': {'contents': history}}, Event())
                resumed = submit(251 + offset * 2, history, **settings, previous_tool_attempt=initial,
                                 previous_tool_revision=owner.revision)
                failed = settle(resumed)
                assert failed[-1]['status'] == 'error' and failed[-1]['tool_history_ready'] is True
                reported = next(item['event'] for item in failed if item.get('event', {}).get('type') == 'error')
                if status:
                    assert reported['upstream_error'] == {'code': status, 'status': canonical}
                else:
                    assert reported['tui_diagnostic']['error_code'] == 'native_tool_binding'
                assert delivered[-1]['response'] == {'result': failure}

            cancel_session = 'c1' * 32
            cancel_flags = {'session': cancel_session, 'generation': 3, 'tools': bash_tools, 'messages_history': True}
            text_waiting.clear()
            cancelled = submit(256, [row('带工具轮取消')], **cancel_flags)
            assert text_waiting.wait(3) and owner.cancel(cancelled, 3)
            assert settle(cancelled)[-1]['status'] == 'cancelled'
            assert supervisor.read_private(checkpoint(cancel_session))['phase'] == 'empty'
            assert settle(submit(257, [row('同窗口的新输入')], **cancel_flags))[-1]['status'] == 'completed'

            model_session = 'c2' * 32
            model_flags = {'session': model_session, 'generation': 3, 'messages_history': True}
            assert settle(submit(258, [row('原档位首轮')], **model_flags))[-1]['status'] == 'completed'
            original_model_state = checkpoint(model_session).read_bytes()
            switched = submit(259, [row('新档位首轮')], **model_flags, model='gemini-3.8-flash-high')
            assert settle(switched)[-1]['status'] == 'completed'
            assert checkpoint(model_session).read_bytes() == original_model_state
            assert actors[-1].model == 'gemini-3.8-flash-high' and actors[-1].previous is None

            def reject_side(number, contents, expected, *, diagnostic_code=None, **flags):
                try:
                    submit(number, contents, **flags)
                except InputError as error:
                    assert str(error) == expected, (number, str(error), expected)
                    assert error.diagnostic_code == diagnostic_code
                else:
                    raise AssertionError(expected)

            # 多 worker 直接完成侧路，主工具信箱仍由同一个热进程接收回填。
            fetch_input = [row('准备两种资料')]
            fetch_tools = [{'functionDeclarations': [{'name': call['name'], 'parametersJsonSchema': {'type': 'object'}}
                                                    for call in fetch_calls]}]
            fetch_results = [{'id': call['id'], 'name': call['name'], 'response': {'result': '合成工具结果'}}
                             for call in fetch_calls]
            fetch_history = [*fetch_input, {'role': 'model', 'parts': [{'text': '合成回复'},
                             *[{'functionCall': call} for call in fetch_calls]]},
                             {'role': 'user', 'parts': [{'functionResponse': result} for result in fetch_results]}]
            side_input = [row('提炼资料内容')]
            shared = {'session': 'd1' * 32, 'generation': 3, 'messages_history': True, 'system_prompt_policy': title_policy}
            owner.config['max_workers'] = 2
            tool_waiting.clear()
            main = submit(640, fetch_input, tools=fetch_tools, system='主轮系统提示', **shared)
            assert tool_waiting.wait(3) and events[-1]['event']['native_tui_tool_parkable'] is False
            main_actor = actors[-1]
            state = checkpoint(shared['session'])
            original = state.read_bytes()
            reject_side(641, fetch_input, 'agy_tui_session_busy', **shared)
            reject_side(642, side_input, 'agy_tui_session_busy', **{**shared, 'messages_history': False})
            reject_side(643, [row('旧问题'), row('旧回复', 'model'), *side_input], 'agy_tui_session_busy',
                        diagnostic_code='agy_tui_distinct_text_history', **shared)
            marker = supervisor.private_dir(state.parent / 'unresolved') / (supervisor._history_key(side_input) + '.json')
            atomic_json(marker, {'request_id': main})
            reject_side(644, side_input, 'agy_tui_session_uncertain', **shared)
            marker.unlink()
            side = submit(645, side_input, system='侧路系统提示', **shared)
            with owner.condition:
                assert owner.condition.wait_for(lambda: side in owner.finished, timeout=3)
                assert owner.attached == {state.parent.name} and set(owner.jobs) == {main}
            assert [item['status'] for item in events if item.get('request_id') == side and item['type'] == 'job_finalized'] == ['completed']
            assert not main_actor.closed and state.read_bytes() == original
            assert actors[-1].previous is None and actors[-1].system == '侧路系统提示' and actors[-1].closed
            deliveries_before_fetch = len(delivered)
            owner.finish_tools({**parked, 'request_id': str(UUID(int=646)), 'previous_request_id': main,
                                'body': {'contents': fetch_history}}, Event())
            hot_next = submit(647, fetch_history, tools=fetch_tools, system='主轮系统提示', **shared,
                              previous_tool_attempt=main, previous_tool_revision=owner.revision)
            assert settle(hot_next)[-1]['status'] == 'completed'
            assert delivered[deliveries_before_fetch:] == fetch_results
            assert owner.idle[state.parent.name].actor is main_actor

            ready = state.read_bytes()
            for number, model in ((648, 'gemini-3.8-flash-low'), (649, 'gemini-3.8-flash-high')):
                assert settle(submit(number, side_input, system='侧路系统提示', model=model, **shared))[-1]['status'] == 'completed'
                assert state.read_bytes() == ready and owner.idle[state.parent.name].actor is main_actor
                assert actors[-1].system == '侧路系统提示' and actors[-1].closed

            # 主轮提交后只保留前文的结构标识。无工具无历史的同模型 Gemini 原生单轮保留会话互斥。
            for number, prior, messages_history in (
                (650, [row('旧问题'), row('旧回复', 'model')], True), (676, [], False),
            ):
                flags = {**shared, 'session': f'{number:064x}'}
                recovery_writing.clear()
                finish_recovery.clear()
                main = submit(number, [*prior, row('主轮仍在生成')], **{**flags, 'messages_history': messages_history})
                assert recovery_writing.wait(3)
                if prior:
                    side = submit(number + 1, side_input, system='侧路系统提示', **flags)
                    with owner.condition:
                        assert owner.condition.wait_for(lambda: side in owner.finished, timeout=3)
                    assert [item['status'] for item in events if item.get('request_id') == side
                            and item['type'] == 'job_finalized'] == ['completed']
                else:
                    reject_side(number + 1, side_input, 'agy_tui_session_busy', **flags)
                finish_recovery.set()
                assert settle(main)[-1]['status'] == 'completed'

            # 模拟首笔网页摘要占用公开会话，另外三笔同模型、同系统词的异文摘要在各自临时工作区并发。
            owner.config['max_workers'] = 4
            first_input = [row('主轮仍在生成')]
            side_system = '独立网页摘要的系统提示'
            for first_number, number, first_system in ((653, 680, None), (660, 661, '首笔网页摘要的系统提示')):
                flags = {**shared, 'session': f'{first_number:064x}'}
                side_writing = {text: Event() for text in ('提炼页面一', '提炼页面二', '提炼页面三')}
                finish_sides = Event()

                def wait_side(actor, prompt, until, cancelled, *, before_write, **options):
                    answer = regular_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
                    if signal := side_writing.get(prompt):
                        signal.set()
                        assert finish_sides.wait(5)
                    return answer

                recovery_writing.clear()
                finish_recovery.clear()
                with patch.object(Actor, 'ask', wait_side):
                    try:
                        first = submit(first_number, first_input, system=first_system, **flags)
                        assert recovery_writing.wait(3)
                        first_actor = actors[-1]
                        state = checkpoint(flags['session'])
                        original = state.read_bytes()
                        reject_side(number, first_input, 'agy_tui_session_busy', system=side_system, **flags)
                        reject_side(number + 1, side_input, 'agy_tui_session_busy', system=first_system,
                                    **{**flags, 'messages_history': False})
                        reject_side(number + 2, [row('旧问题'), row('旧回复', 'model'), *side_input],
                                    'agy_tui_session_busy', diagnostic_code='agy_tui_distinct_text_history',
                                    system=first_system, **flags)
                        # 同文带工具首轮仍须与在途无工具单轮双向互斥；带历史的带工具请求亦继续互斥。
                        reject_side(number + 3, first_input, 'agy_tui_session_busy', system=first_system,
                                    tools=fetch_tools, **flags)
                        reject_side(number + 13, [row('旧问题'), row('旧回复', 'model'), *side_input],
                                    'agy_tui_session_busy', diagnostic_code='agy_tui_distinct_text_history',
                                    system=first_system, tools=fetch_tools, **flags)
                        input_key = supervisor._history_key(side_input)
                        prompt_sha = sha256(side_input[0]['parts'][0]['text'].encode()).hexdigest()
                        for offset, receipt_type, key, code in (
                            (4, 'unresolved', input_key, 'agy_tui_session_uncertain'),
                            (5, 'cancelled', prompt_sha, 'agy_tui_turn_cancelled'),
                            (6, 'unresolved', 'recovery-' + input_key, 'agy_tui_session_uncertain'),
                        ):
                            marker = supervisor.private_dir(state.parent / receipt_type) / (key + '.json')
                            atomic_json(marker, {'request_id': first})
                            reject_side(number + offset, side_input, code, system=first_system, **flags)
                            marker.unlink()
                        side_jobs, side_actors = [], []
                        for side_number, (text, signal) in enumerate(side_writing.items(), number + 7):
                            side_jobs.append(submit(side_number, [row(text)], system=first_system, **flags))
                            assert signal.wait(3)
                            side_actors.append(actors[-1])
                        with owner.condition:
                            assert owner.running == 4 and owner.attached == {state.parent.name}
                            assert set(owner.jobs) == {first, *side_jobs}
                            assert all(owner.jobs[job].side_query and owner.jobs[job].checkpoint_scope is None
                                       for job in side_jobs)
                        assert state.read_bytes() == original and not first_actor.closed
                        assert len({actor.home for actor in [first_actor, *side_actors]}) == 4
                        assert all(actor.previous is None and actor.system == (first_system or '') for actor in side_actors)
                        reject_side(number + 10, [row('提炼页面一')], 'agy_tui_session_busy', system=side_system, **flags)

                        finish_recovery.set()
                        with owner.condition:
                            assert owner.condition.wait_for(lambda: first in owner.finished, timeout=3)
                            assert not owner.attached and set(owner.jobs) == set(side_jobs)
                        ready = state.read_bytes()
                        assert supervisor.read_private(state)['phase'] == 'ready'
                        reject_side(number + 11, [row('提炼页面一')], 'agy_tui_session_busy', system=side_system, **flags)
                    finally:
                        finish_recovery.set()
                        finish_sides.set()
                with owner.condition:
                    assert owner.condition.wait_for(lambda: all(job in owner.finished for job in side_jobs), timeout=3)
                assert all(settle(job)[-1]['status'] == 'completed' for job in [first, *side_jobs])
                assert state.read_bytes() == ready and all(actor.closed for actor in side_actors)

                # 首笔摘要进入 ready 后，系统词失配的同档侧路仍走临时工作区。
                assert settle(submit(number + 12, side_input, system=side_system, **flags))[-1]['status'] == 'completed'
                assert state.read_bytes() == ready and owner.idle[state.parent.name].actor is first_actor
                assert actors[-1].previous is None and actors[-1].system == side_system and actors[-1].closed

            # 单 worker 停放并释放进程后，侧路可以使用另一档模型，原结果仍可冷接续。
            with owner.condition:
                owner.config['max_workers'] = 1
                idle = list(owner.idle.values())
                owner.idle.clear()
            for item in idle:
                item.actor.close()
            shared['session'] = 'd2' * 32
            tool_waiting.clear()
            main = submit(655, fetch_input, tools=fetch_tools, system='主轮系统提示', **shared)
            assert tool_waiting.wait(3) and events[-1]['event']['native_tui_tool_parkable'] is True
            owner.finish_tools({**parked, 'request_id': str(UUID(int=656)), 'previous_request_id': main}, Event())
            assert settle(main)[-1]['history_closed']['request_id'] == main
            state = checkpoint(shared['session'])
            original = state.read_bytes()
            assert supervisor.read_private(state)['parked_tool']['calls'] == fetch_calls
            side = submit(657, side_input, system='侧路系统提示', model='gemini-3.8-flash-high', **shared)
            assert settle(side)[-1]['status'] == 'completed' and state.read_bytes() == original
            assert actors[-1].previous is None and actors[-1].system == '侧路系统提示' and actors[-1].closed
            cold_next = submit(658, fetch_history, tools=fetch_tools, system='主轮系统提示', **shared)
            assert settle(cold_next)[-1]['status'] == 'completed'
            assert 'parked_tool' not in supervisor.read_private(state)
            assert delivered[deliveries_before_fetch:] == fetch_results
        finally:
            exit_process.set()
            finish_recovery.set()
            owner.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_request_recovery(self) -> None:
        """在独立解释器中联合核对原操作的身份恢复与 V2 附件输入。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = """
import sys
import unittest
sys.path[:0] = sys.argv[1:]
unittest.main(module='test_tui_request_recovery', argv=['unittest'])
"""
        subprocess.run([sys.executable, '-B', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_tui_current_inline_images_keep_text_and_validation_paths(self) -> None:
        """验证当前多段文字、真实图片和私有错误字段归属。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import base64
import struct
import sys
import zlib
sys.path[:0] = sys.argv[1:]
from types import SimpleNamespace
from agy_runtime import interactive, tui_history, tui_rejections
from agy_runtime.contract import InputError

rows = ['上轮回复', '  ▸ 📎 2 media attached (2 files)', '', '', '─' * 24, '>', '─' * 24, '? for shortcuts']
terminal = SimpleNamespace(projection=SimpleNamespace(_visible_rows=lambda: rows))
assert tui_history._attachment_count(terminal) == 2
rows.insert(2, '本轮普通正文')
assert tui_history._attachment_count(terminal) == 0

def chunk(kind, raw):
    return struct.pack('>I', len(raw)) + kind + raw + struct.pack('>I', zlib.crc32(kind + raw))
png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0)) +
       chunk(b'IDAT', zlib.compress(b'\0\x01\x02\x03')) + chunk(b'IEND', b''))
data = base64.b64encode(png).decode()

def parse(part, images, offset=0):
    return interactive.text_turn({'contents': [{'role':'user','parts':[{'text':'原'},{'text':'始'},{'text':'问题'},part]}]},
                                 contents_offset=360, parts_offset=offset, current_images=images)

images = []
assert parse({'inline_data':{'mime_type':'image/png','data':data}}, images) == ('原始问题', [])
assert len(images) == 1 and base64.b64decode(images[0]['data']) == png
old_media = {'role':'user','parts':[{'functionResponse':{'id':'old', 'name':'lookup', 'response':{'ok':True},
    'parts':[{'inlineData':{'mimeType':'image/png','data':data}}]}}]}
from copy import deepcopy
from agy_runtime.tui_supervisor import _history_key
typed = {'type':'image','source':{'type':'base64','media_type':'image/png','data':data}}
for identity in ({'id':'old','name':'lookup'}, {'id':'orphan'}):
    record = {'functionResponse':{**identity,'response':{'result':[{'type':'text','text':'图前'},
        typed,{'type':'text','text':'图后'}], 'is_error':True}}}
    original = [{'role':'user','parts':[record]}]
    raw = deepcopy(original)
    key = _history_key(original)
    archive = tui_history.client_history(original, messages=True)
    assert archive.images == images and data not in ''.join(archive.pages)
    assert '图前' in ''.join(archive.pages) and '图后' in ''.join(archive.pages)
    assert raw == original and _history_key(original) == key
    assert not tui_history.client_history(original).images
    broken = deepcopy(original)
    broken[0]['parts'][0]['functionResponse']['response']['result'][1]['source']['data'] = 'YWJj'
    try:
        tui_history.client_history(broken, messages=True)
    except InputError as exc:
        assert exc.field == '/body/contents/0/parts/0/functionResponse/response/result/1/source/data'
        assert tui_rejections.STANDARD_FIELD.fullmatch(exc.field)
    else:
        raise AssertionError('无效的 Messages 工具图片必须标出真实结果字段')
archive = tui_history.client_history([old_media])
assert archive.images == images
assert tui_history.client_history([{'role':'model','parts':old_media['parts'][0]['functionResponse']['parts']}]).images == images
assert '"image":1' in ''.join(archive.pages) and data not in ''.join(archive.pages)
bad = {'role':'user','parts':[{'functionResponse':{**old_media['parts'][0]['functionResponse'],
    'parts':[{'inlineData':{'mimeType':'image/png','data':'YWJj'}}]}}]}
try:
    tui_history.client_history([bad])
except InputError as exc:
    assert exc.field == '/body/contents/0/parts/0/functionResponse/parts/0/inlineData/data'
    assert tui_rejections.STANDARD_FIELD.fullmatch(exc.field)
else:
    raise AssertionError('真正的历史附件仍须可解码')
only = []
assert interactive.text_turn({'contents':[{'parts':[{'inlineData':{'mimeType':'image/png','data':data}}]}]},
                             current_images=only)[0] == '本轮用户仅提交图片附件。'
assert only == images
# 原编辑框在重绘前看不到刚粘贴的指示。一次正常重绘必须保留同一份已写入附件。
import tempfile
from pathlib import Path
pending = bytearray()
paths = []
resizes = []
rows[:] = ['旧内容', '─' * 24, '>', '─' * 24, '? for shortcuts']
def advance(until, cancelled):
    if pending:
        raw = bytes(pending)
        assert raw.startswith(b'\x1b[200~') and raw.endswith(b'\x1b[201~')
        path = Path(raw[6:-6].decode())
        assert path.read_bytes() == png
        paths.append(path)
        pending.clear()
def redraw():
    resizes.append(True)
    rows[:] = ['  ▸ 📎 1 media attached (file)', '', '', '─' * 24, '>', '─' * 24, '? for shortcuts']
terminal.pending, terminal.advance, terminal.redraw = pending, advance, redraw
with tempfile.TemporaryDirectory() as root:
    tui_history.attach_images(images, Path(root), terminal, None, None)
assert len(paths) == len(resizes) == 1 and not paths[0].exists()

for part, suffix, code in [
        ({'inlineData':{'mimeType':'audio/wav','data':data}}, 'inlineData/mimeType','unsupported_gemini_media_type'),
        ({'inline_data':{'mime_type':'video/x-matroska','data':data}}, 'inline_data/mime_type','unsupported_gemini_media_type'),
        ({'inlineData':{'data':data}}, 'inlineData/mimeType','invalid_gemini_media'),
        ({'inlineData':{'mimeType':'image/png','data':'YWJj'}}, 'inlineData/data','invalid_gemini_png'),
        ({'inlineData':{'mimeType':'image/jpeg','data':data}}, 'inlineData/data','invalid_gemini_media'),
        ({'fileData':{'fileUri':'file:///private/sample.png'}}, 'fileData',None)]:
    target = []
    try:
        parse(part, target, offset=2)
    except InputError as error:
        assert str(error) == 'agy_tui_input_unsupported' and error.diagnostic_code == code
        assert error.field == '/body/contents/360/parts/5/' + suffix and tui_rejections.STANDARD_FIELD.fullmatch(error.field)
    else:
        raise AssertionError('输入校验应在提交前拒绝')
    assert not target
video_b64 = base64.b64encode(b'\x00\x00\x00\x14ftypisom\x00\x00\x02\x00isom').decode()
for mime, ext in (('video/mp4', '.mp4'), ('video/webm', '.webm'), ('video/quicktime', '.mov'), ('video/x-msvideo', '.avi')):
    v_target = []
    assert parse({'inline_data': {'mime_type': mime, 'data': video_b64}}, v_target, offset=2) == ('原始问题', [])
    assert len(v_target) == 1 and v_target[0]['type'] == 'video' and v_target[0]['mimeType'] == mime
    only_vid = []
    assert interactive.text_turn({'contents': [{'parts': [{'inlineData': {'mimeType': mime, 'data': video_b64}}]}]},
                                 current_images=only_vid)[0] == '本轮用户仅提交视频或媒体附件。'
    # attach_images 正确写出对应视频后缀，且在原厂编辑框打印超限提示（含折行）时秒级抛出 AttachmentTooLarge。
    vid_paths = []
    rows[:] = ['旧内容', '─' * 24, '>', '─' * 24, '? for shortcuts']
    def advance_vid(until, cancelled):
        if pending:
            raw_p = bytes(pending)
            p = Path(raw_p[6:-6].decode())
            assert p.suffix == ext
            vid_paths.append(p)
            pending.clear()
            rows[:] = ['  ▸ 📎 1 media attached (file)', '', '─' * 24, '>', '─' * 24, '? for shortcuts']
    terminal.advance = advance_vid
    with tempfile.TemporaryDirectory() as root:
        tui_history.attach_images(v_target, Path(root), terminal, None, None)
    assert len(vid_paths) == 1 and not vid_paths[0].exists()
    rows[:] = ['旧内容', '─' * 24, '>', '─' * 24, '? for shortcuts']
    def advance_too_large(until, cancelled):
        if pending:
            raw_p = bytes(pending)
            p = Path(raw_p[6:-6].decode())
            pending.clear()
            rows[:] = ['旧内容', '─' * 24, f"> couldn't attach {p.name}:", 'media too large: 52428801 bytes (max 52428800)', '─' * 24, '? for shortcuts']
    terminal.advance = advance_too_large
    try:
        with tempfile.TemporaryDirectory() as root:
            tui_history.attach_images(v_target, Path(root), terminal, None, None)
    except tui_history.AttachmentTooLarge as err:
        assert str(err) == 'media_too_large'
        assert err.field == '/body/contents/360/parts/5/inline_data/data'
        assert tui_rejections.public_fields(err) == {
            'input_field': '/body/contents/360/parts/5/inline_data/data',
            'input_code': 'media_too_large',
        }
    else:
        raise AssertionError('编辑框出现 media too large 应立即抛 AttachmentTooLarge')
pdf_bad_target = []
try:
    parse({'inlineData':{'mimeType':'application/pdf','data':data}}, pdf_bad_target, offset=2)
except InputError as error:
    assert str(error) == 'invalid_gemini_media'
    assert error.field == '/body/contents/360/parts/5/inlineData/data' and tui_rejections.STANDARD_FIELD.fullmatch(error.field)
else:
    raise AssertionError('非 PDF 魔数应以 invalid_gemini_media 拒绝')
assert not pdf_bad_target
pdf_ok_target = []
pdf_b64 = base64.b64encode(b'%PDF-1.4\nminimal').decode()
assert parse({'inlineData':{'mimeType':'application/pdf','data':pdf_b64,'displayName':'doc.pdf'}}, pdf_ok_target, offset=2) == ('原始问题', [])
assert len(pdf_ok_target) == 1 and pdf_ok_target[0]['type'] == 'pdf' and pdf_ok_target[0]['displayName'] == 'doc.pdf'
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
                        str(artifact.REPO / 'services/orchestrator')], check=True)

    def test_registered_tool_schema_and_history_compatibility(self) -> None:
        """从每份候选实际导入，核对可逆工具、只读历史和活跃回填。@return 无。"""
        program = r"""
import copy
from hashlib import sha256
from pathlib import Path
import sys
sys.path[:0] = sys.argv[1:3]
from agy_runtime.contract import InputError
from agy_runtime.gemini_contract import continuation_results, definitions, transport_body
from agy_runtime.tool_schema import caller_arguments, mcp_declarations
request = {'generationConfig':{'frequencyPenalty':0.0, 'presencePenalty':0, 'temperature':0.8},
           'labels':{}, 'cachedContent':None, 'contents':[{'parts':[{'text':'测试'}]}]}
original_request = copy.deepcopy(request)
assert transport_body(request) == {'generationConfig':{'temperature':0.8}, 'contents':request['contents']}
assert request == original_request
for penalty in (False, 1, -0.5, '0'):
    assert transport_body({'generationConfig':{'presencePenalty':penalty}})['generationConfig']['presencePenalty'] is penalty
assert transport_body({'labels':{'user':'tag'},'cachedContent':'cachedContents/123'}) == {
    'labels':{'user':'tag'},'cachedContent':'cachedContents/123'}
props = {'all':True, 'none':False}
assert definitions({'tools':[{'functionDeclarations':[{'name':'inspect','behavior':'UNSPECIFIED',
    'parametersJsonSchema':{'type':'object','properties':props}}]}]}, [])[0]['input_schema']['properties'] == props
tool = 'docs:find'
collision = 'fn_' + sha256(tool.encode()).hexdigest()[:32]
definition = {'name':tool, 'parametersJsonSchema':{'$ref':'#/$defs/Args',
    '$defs':{'Args':{'type':'object','properties':{'toolSummary':{'type':'string'}}}}},
    'responseJsonSchema':{'type':'string'}}
original = copy.deepcopy(definition)
parsed = definitions({'tools':[{'functionDeclarations':[definition,{'name':collision}]}]}, [])
wire, aliases = mcp_declarations([{'name':d['name'],'description':d['description'],'inputSchema':d['input_schema']} for d in parsed])
assert definition == original and len(aliases) == len(wire) == 2
assert wire[1]['name'] == collision and wire[0]['name'] != collision
assert '返回值 Schema' in wire[0]['description']
assert caller_arguments(aliases, wire[0]['name'], {'arguments':{'toolSummary':'业务'}}) == (tool, {'toolSummary':'业务'})
if sys.argv[3] == 'native':
    from agy_runtime.gemini_contract import native_history
    from agy_runtime.tool_broker import Broker
    from types import SimpleNamespace
    named = {'name':tool,'id':'one','args':{'toolSummary':'业务'}}
    history = [{'role':'model','parts':[{'functionCall':named}]},
               {'parts':[{'functionResponse':{'name':tool,'id':'one','response':{'ok':True}}}]}]
    mapped = native_history(history,native_model='MODEL_GEMINI_3_8_FLASH')
    Broker.map_history(SimpleNamespace(names=aliases), mapped)
    assert mapped[0]['plannerResponse']['toolCalls'][0] == mapped[1]['metadata']['toolCall']
    assert mapped[1]['metadata']['toolCall']['name'] == wire[0]['name']
    import json
    assert json.loads(mapped[1]['metadata']['toolCall']['argumentsJson']) == {'arguments':{'toolSummary':'业务'}}
    call = {'role':'model','parts':[{'functionCall':{'name':'read','id':'first','args':{}}}]}
    reply = {'parts':[{'functionResponse':{'name':'read','id':'other','response':{'raw':True}}}]}
    question = {'parts':[{'text':'当前'},{'text':'问题'}]}
    records = [call, reply, question]
    steps = native_history(records, native_model='MODEL_GEMINI_3_8_FLASH')
    assert not any('generic' in item for item in steps)
    assert 'first' in steps[0]['plannerResponse']['response'] and 'other' in steps[1]['userInput']['userResponse']
    assert steps[-1]['userInput']['userResponse']=='当前问题'
    value = {'name':'read','id':'first','args':{}}
    try:
        continuation_results({'contents':[question]},[value],{'contents':[question,call,reply]})
    except InputError as exc:
        assert str(exc)=='gemini_pending_results_mismatch'
    else:
        raise AssertionError('历史兼容破坏了原轮回填归属')
else:
    from agy_runtime.interactive import editor_prompt, text_turn
    from agy_runtime.tui_caller_tools import tool_definitions
    for message in ('请 @小明 看', 'help@example.com','/v1/models 是什么？','! 是什么？'):
        assert text_turn({'contents':[{'parts':[{'text':message}]}]}) == (message, [])
        assert message in editor_prompt(message)
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from agy_runtime.interactive import ModelInputError, TRANSCRIPT, _log_cursor, _model_input_error
    message = 'agent executor error: generating and executing: Error 400, Message: Invalid value at generationConfig.responseSchema, Status: INVALID_ARGUMENT, Details: []'
    receipt = 'Error ID: 00000000-0000-4000-8000-000000000000-1'
    border = '─' * 80
    rows = []
    view = SimpleNamespace(screen=SimpleNamespace(columns=80), _visible_rows=lambda:rows)
    with TemporaryDirectory() as tmp:
        home = Path(tmp)
        logs = home / TRANSCRIPT.parent / 'log'
        logs.mkdir(parents=True)
        log = logs / 'cli-20261204_000000.log'
        line = 'E1204 12:00:00.000000  1 errorreport.go:282] ' + message + '\n'
        log.write_text(line)
        cursor = _log_cursor(home, view)
        rows[:] = ['⚠ ' + message, receipt, '', border, '>', border]
        _model_input_error(view, cursor)
        stale = _log_cursor(home, view)
        with log.open('a') as stream:
            stream.write(line)
        _model_input_error(view, stale)
        try:
            _model_input_error(view, cursor)
        except ModelInputError as exc:
            assert (exc.canonical, exc.public_field) == ('INVALID_ARGUMENT', 'generationConfig.responseSchema')
        else:
            raise AssertionError('原厂本轮拒绝缺失')
    disabled = {'toolConfig':{'functionCallingConfig':{'mode':'NONE'}},'tools':[{'unused':True}]}
    assert tool_definitions(disabled)==[]
    from tempfile import TemporaryDirectory
    from agy_runtime.tui_supervisor import _restore_visible_history, _save_visible_history
    with TemporaryDirectory() as folder:
        folder = Path(folder)
        seed = [{'parts':[{'text':'大' * 1050000}]}]
        answer = {'role':'model','parts':[{'text':'公开回复'}]}
        first = _save_visible_history(folder,None,seed,seed,answer)
        later = [{'parts':[{'text':'增量'}]}]
        next_head = _save_visible_history(folder,{'history_key':first['key'],'visible_history':first},later,later,answer)
        assert first['bytes'] > 2 * 1024**2 and next_head['bytes'] < 1024
        assert _restore_visible_history(folder,next_head,next_head['key']) == [*seed,answer,*later,answer]
        try:
            _restore_visible_history(folder,next_head,'0'*64)
        except InputError as error:
            assert str(error)=='agy_tui_history_unverified'
        else:
            raise AssertionError('接受了其他前缀的历史记录')
"""
        root = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program,
                        str(root), str(artifact.REPO / 'services/orchestrator'), 'tui'], check=True)

    def test_tui_hot_continuation_survives_expired_snapshot_with_managed_refresh_relay(self) -> None:
        """核对受管刷新热续轮在原快照到期后携带有效新代次仍可完成接续，冷启动与缺中继/非法代次仍严格拒绝。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import hashlib
import json
import sys
import time
from collections import OrderedDict, deque
from threading import Condition, Event
from types import SimpleNamespace
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import tui_supervisor as supervisor
from agy_runtime.contract import InputError
from agy_runtime.system_prompt import default_policy

owner = supervisor.TuiSupervisor.__new__(supervisor.TuiSupervisor)
owner.config = {'account_id': 27, 'environment_id': 'env-27', 'environment_generation': 1, 'max_workers': 2}
owner.condition = Condition()
owner.jobs = {}
owner.finished = deque(maxlen=32)
owner.receipts = OrderedDict()
owner.controls = {}
owner.attached = set()
owner.idle = OrderedDict()
owner.closed = False
owner.revision = 'b' * 64
owner.relay = object()
owner.refresh_snapshot = None
owner.credential_generation = 84
owner.credential_identity = None

now_ms = int(time.time() * 1000)
expired_orig = {'account_id': 27, 'credential_generation': 84, 'access_token': 'at-old-84',
                'expires_at': now_ms - 5_000, 'email': 'acct27@example.invalid'}
fresh_next = {'account_id': 27, 'credential_generation': 85, 'access_token': 'at-new-85',
              'expires_at': now_ms + 3_000_000, 'email': 'acct27@example.invalid'}
expired_relay = {**fresh_next, 'expires_at': now_ms - 1_000}
lower_gen_relay = {**fresh_next, 'credential_generation': 83}

session = 'ab' * 32
scope = hashlib.sha256(json.dumps([27, 'env-27', 1, 3, session]).encode()).hexdigest()
tools = [{'functionDeclarations': [{'name': 'Read', 'parametersJsonSchema': {'type': 'object'}}]}]
call = {'id': 'call-1', 'name': 'Read', 'args': {'path': 'a.py'}}
contents = [
    {'role': 'user', 'parts': [{'text': '检查文件'}]},
    {'role': 'model', 'parts': [{'functionCall': call}]},
    {'role': 'user', 'parts': [{'functionResponse': {'id': 'call-1', 'name': 'Read', 'response': {'ok': True}}}]},
]
history_key = supervisor._history_key(contents)
prev_id = str(UUID(int=100))

def make_original(*, relay_enabled=True, parkable=None, until_offset=300.):
    now_mono = time.monotonic()
    job = supervisor.TurnJob(
        api_token_id=3,
        cancelled=Event(),
        value={
            'request_id': prev_id,
            'credential_snapshot': dict(expired_orig),
            'model': 'gemini-3-flash',
            'native_model': 'MODEL_GEMINI_3_FLASH',
            'tool_definitions': supervisor.interactive.tool_definitions({'tools': tools}),
            'effective_progress_prompt': None,
            'effective_subagent_prompt': None,
            'agent_system_sha256': None,
            'reminder_sha256': None,
            'system_prompt_policy': default_policy(),
        },
        until=now_mono + until_offset,
        scope=scope,
        revision=owner.revision,
        checkpoint_scope=scope,
        calls=[call],
        receipt=(history_key, [{'id': 'call-1', 'name': 'Read', 'response': {'ok': True}}]),
        parkable=relay_enabled if parkable is None else parkable,
        relay_enabled=relay_enabled,
        wait_cap=now_mono + supervisor.TOOL_WAIT_SECONDS,
    )
    owner.jobs[prev_id] = job
    return job

def make_raw(number, snapshot, *, relay=None, previous=prev_id):
    raw = {
        'schema_version': 1,
        'type': 'submit',
        'request_id': str(UUID(int=number)),
        'account_id': 27,
        'environment_id': 'env-27',
        'environment_generation': 1,
        'api_token_id': 3,
        'credential_snapshot': dict(snapshot),
        'model': 'gemini-3-flash',
        'native_model': 'MODEL_GEMINI_3_FLASH',
        'body': {'contents': contents, 'tools': tools},
        'deadline_unix_ms': int((time.time() + 60) * 1000),
        'client_session': session,
        'messages_history': True,
    }
    if previous is not None:
        raw['previous_tool_attempt'] = previous
        raw['previous_tool_revision'] = owner.revision
    if relay is not None:
        raw['credential_relay'] = dict(relay)
    return raw

def expect_rejected(raw, code):
    try:
        owner.submit(raw)
    except InputError as error:
        assert str(error) == code, (str(error), code)
    else:
        raise AssertionError(f'应拒绝输入：{code}')

# 1. 安全负例：冷启动过期快照（即使附带有效中继）、缺中继、过期中继、低代次中继、无 relay、不可停放轮一律拒绝。
make_original(relay_enabled=True)
expect_rejected(make_raw(101, expired_orig, relay=fresh_next, previous=None), 'invalid_access_snapshot')
expect_rejected(make_raw(102, expired_orig, relay=None), 'invalid_access_snapshot')
expect_rejected(make_raw(103, expired_orig, relay=expired_relay), 'invalid_access_snapshot')
expect_rejected(make_raw(104, expired_orig, relay=lower_gen_relay), 'invalid_access_snapshot')
owner.relay = None
expect_rejected(make_raw(105, expired_orig, relay=fresh_next), 'invalid_access_snapshot')
owner.relay = object()
owner.jobs.clear()
unparkable = make_original(relay_enabled=False, until_offset=10.)
expect_rejected(make_raw(106, expired_orig, relay=fresh_next), 'invalid_access_snapshot')
# 未启用受管刷新的轮次在 _record_refresh 时不得被延长等待截止。
before_unparkable = unparkable.until
with owner.condition:
    owner._record_refresh(fresh_next)
assert unparkable.until == before_unparkable

# 2. 正例：启用受管刷新的等待轮（含 parkable=False 的有会话 WebSearch 轮次），即使原 until 已近到期，携带有效新代次仍可延长并热续轮成功。
for case_num, case_parkable in ((107, True), (108, False)):
    owner.jobs.clear()
    owner.refresh_snapshot = None
    live = make_original(relay_enabled=True, parkable=case_parkable, until_offset=-1.)
    far_future = {**fresh_next, 'expires_at': now_ms + (supervisor.TOOL_WAIT_SECONDS + 3600) * 1000}
    owner.submit(make_raw(case_num, expired_orig, relay=far_future))
    assert live.following is not None and live.following.value['request_id'] == str(UUID(int=case_num))
    assert owner.refresh_snapshot['access_token'] == 'at-new-85'
    # 等待截止延展不得突破 TOOL_WAIT_SECONDS 的硬上限。
    assert live.until <= live.wait_cap + 1e-6 and live.until > time.monotonic() + 1000
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_scoped_websearch_after_original_expiry_continues_hot_via_relay(self) -> None:
        """核对长会话跨越原启动快照到期点后发出 WebSearch 时，仍按受管刷新最新快照计算 tool_wait_expires_at_ms 并允许热续轮，
        且超时不落盘停放、匿名无会话轮仍保持原快照到期约束。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import hashlib, json, os, sys, tempfile, threading, time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import tui_supervisor
from agy_runtime.system_prompt import default_policy

with tempfile.TemporaryDirectory() as root_dir:
    root = Path(root_dir)
    owner = tui_supervisor.TuiSupervisor.__new__(tui_supervisor.TuiSupervisor)
    owner.config = {'account_id': 27, 'environment_id': 'env-27', 'environment_generation': 1,
                    'max_workers': 2, 'proxy_url': None}
    owner.root = root
    owner.sessions = root / 'sessions'
    owner.sessions.mkdir()
    owner.condition = tui_supervisor.threading.Condition()
    owner.diagnostic_lock = tui_supervisor.threading.Lock()
    owner.jobs = {}
    owner.finished = tui_supervisor.deque(maxlen=16)
    owner.receipts = tui_supervisor.OrderedDict()
    owner.controls = {}
    owner.attached = set()
    owner.idle = tui_supervisor.OrderedDict()
    owner.running = 0
    owner.reaping = []
    owner.closed = False
    owner.revision = 'e' * 64
    owner.relay = object()
    now_ms = int(time.time() * 1000)
    # 模拟热进程启动时第 412 代尚有效，但在模型思考期间跨过过期点；同时第 413 代刷新快照已就绪。
    expiring_at = now_ms + 120
    later_ms = now_ms + 30 * 60 * 1000
    orig_snap = {'account_id': 27, 'credential_generation': 412, 'access_token': 'at-412',
                 'expires_at': expiring_at, 'email': 'acct27@example.invalid'}
    fresh_snap = {'account_id': 27, 'credential_generation': 413, 'access_token': 'at-413',
                  'expires_at': later_ms, 'email': 'acct27@example.invalid'}
    owner.refresh_snapshot = dict(fresh_snap)
    owner.credential_generation = 412
    owner.credential_identity = hashlib.sha256(b'at-412').digest()
    owner.pool = SimpleNamespace(acquire=lambda: os.dup(0))
    events = []
    waiting = Event()
    def emit(kind, req_id=None, **fields):
        events.append({'type': kind, 'request_id': req_id, **fields})
        if kind == 'native_event' and fields.get('event', {}).get('native_tool_pending'):
            waiting.set()
    owner.emit = emit

    session = 'a' * 64
    scope = hashlib.sha256(json.dumps([27, 'env-27', 1, 3, session]).encode()).hexdigest()
    owner.attached.add(scope)
    req1 = str(UUID(int=901))
    req2 = str(UUID(int=902))
    tools = [{'functionDeclarations': [{'name': 'WebSearch', 'parametersJsonSchema': {'type': 'object'}}]}]
    tool_defs = tui_supervisor.interactive.tool_definitions({'tools': tools})
    call = {'id': 'ws-1', 'name': 'WebSearch', 'args': {'query': 'aliyun snapshot billing'}}
    contents1 = [{'role': 'user', 'parts': [{'text': '核实阿里云官方计费规则'}]}]
    contents2 = [
        *contents1,
        {'role': 'model', 'parts': [{'text': '我最后向阿里云官方文档核实一下。'}, {'functionCall': call}]},
        {'role': 'user', 'parts': [{'functionResponse': {'id': 'ws-1', 'name': 'WebSearch', 'response': {'result': 'ok'}}}]},
    ]
    value1 = {
        'request_id': req1, 'api_token_id': 3, 'account_id': 27,
        'environment_id': 'env-27', 'environment_generation': 1,
        'credential_snapshot': dict(orig_snap),
        'model': 'gemini-4-neon', 'native_model': 'MODEL_PLACEHOLDER_M535',
        'body': {'contents': contents1, 'tools': tools},
        'input_prefix': (1, tui_supervisor._history_key(contents1)),
        'generation_config': {}, 'tool_definitions': tool_defs, 'current_images': [],
        'prior_history': [], 'history_reminder': '', 'tui_projection': False,
        'messages_history': True, 'capture_enabled': False, 'policy_report': None,
        'agent_system': '', 'agent_system_sha256': None, 'applied_reminder': None,
        'effective_progress_prompt': None, 'effective_subagent_prompt': None,
        'reminder_sha256': None, 'system_prompt_policy': default_policy(),
        'allow_empty_suggestion': False, 'history_prompt_key': False,
        'prompt_sha256': 'f' * 64, 'plain_input_key': None,
        'requested_safety_settings': [], 'auto_compact_override': '',
    }
    cancelled = Event()
    owner.jobs[req1] = tui_supervisor.TurnJob(3, cancelled, value1, time.monotonic() + 60, scope, owner.revision,
                                              checkpoint_scope=scope)
    created, resumed = [], []

    class WebSearchActor:
        compact = ''
        can_add_tools = False
        page_reader = None
        def __init__(self, image, folder, *args, **kwargs):
            self.home = Path(folder) / 'home'
            self.home.mkdir(parents=True, exist_ok=True)
            self.tools = tool_defs
            self.closed = False
            created.append(self)
        def alive(self):
            return not self.closed
        def close(self):
            self.closed = True
        def ask(self, prompt, until, cancel_event, *, before_write, **options):
            before_write()
            # 等原启动快照真正跨过过期时刻后再返回 WebSearch 工具调用，精准复现线上故障窗口。
            while int(time.time() * 1000) <= expiring_at:
                time.sleep(0.02)
            return {'session': str(UUID(int=999)), 'worker_id': str(UUID(int=998)),
                    'step': 1, 'text': '我最后向阿里云官方文档核实一下。', 'usage': {}, 'calls': [call]}
        def resume_tools(self, results, until, cancel_event, *, on_delivered, **options):
            resumed.append(results)
            on_delivered()
            return {'session': str(UUID(int=999)), 'worker_id': str(UUID(int=998)),
                    'step': 2, 'text': '已核实完成。', 'usage': {}}

    fake_module = SimpleNamespace(
        Conversation=WebSearchActor,
        ATTEMPT_DIAGNOSTICS=True,
        TRACKS_SUBMISSION=True,
        MANAGED_REFRESH=True,
        AUTO_COMPACT=False,
        TEXT_PROJECTION=False,
        TOOL_PROJECTION=False,
        TOOL_TEXT_FOLLOWUP=False,
    )
    chosen = (None, 'builtin', owner.revision, fake_module, None)
    worker = threading.Thread(
        target=owner._execute,
        args=(value1, '核实阿里云官方计费规则', time.monotonic() + 60, scope, cancelled, chosen),
        daemon=True,
    )
    worker.start()
    assert waiting.wait(3), events
    observed_ms = int(time.time() * 1000)
    assert expiring_at < observed_ms
    pending = [ev['event'] for ev in events if ev['type'] == 'native_event' and ev.get('request_id') == req1
               and ev['event'].get('native_tool_pending')][-1]
    assert pending['native_tui_tool_can_park'] is False, pending
    assert pending['native_tui_credential_relay'] is True, pending
    assert pending['tool_wait_expires_at_ms'] == later_ms and pending['tool_wait_expires_at_ms'] > observed_ms, pending

    done = Event()
    owner.finish_tools({'request_id': str(UUID(int=903)), 'previous_request_id': req1,
                        'api_token_id': 3, 'body': {'contents': contents2, 'tools': tools}}, done)
    owner.submit({
        'schema_version': 1, 'type': 'submit', 'request_id': req2,
        'account_id': 27, 'environment_id': 'env-27', 'environment_generation': 1,
        'api_token_id': 3, 'credential_snapshot': dict(orig_snap),
        'credential_relay': dict(fresh_snap),
        'model': 'gemini-4-neon', 'native_model': 'MODEL_PLACEHOLDER_M535',
        'body': {'contents': contents2, 'tools': tools},
        'deadline_unix_ms': int((time.time() + 60) * 1000),
        'client_session': session, 'messages_history': True,
        'previous_tool_attempt': req1, 'previous_tool_revision': owner.revision,
    })
    worker.join(timeout=5)
    assert not worker.is_alive()

    assert len(created) == 1, '应复用同一活体进程完成 WebSearch 跨代热续轮'
    assert len(resumed) == 1 and resumed[0][0]['id'] == 'ws-1', resumed
    final2 = [ev for ev in events if ev['type'] == 'job_finalized' and ev.get('request_id') == req2][-1]
    assert final2['status'] == 'completed', final2
    # 确认没有写入任何停放检查点。
    state_file = owner.sessions / scope / 'session.json'
    assert not state_file.exists() or 'parked_tool' not in tui_supervisor.read_private(state_file)
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_pre_write_stall_records_stage_milestones_and_rejected_diagnostic(self) -> None:
        """核对写前各阻塞阶段均记录脱敏里程碑、进程状态与新进程日志，且 BeforeSendRejected 携带 tui_diagnostic。@return 无。"""
        orchestrator = artifact.REPO / 'services/orchestrator'
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
import tty
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, tui_supervisor
from agy_runtime.contract import InputError

def make_actor(home, *, ready=False, caller=None, startup_logs=None, pending_seed=None):
    master, slave = os.openpty()
    tty.setraw(slave)
    terminal = interactive.Terminal.__new__(interactive.Terminal)
    terminal.master = master
    terminal.pending = bytearray()
    terminal.partial = b''
    terminal.recent = b''
    terminal.has_error_card = False
    terminal.process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
    terminal.projection = SimpleNamespace(_visible_rows=lambda: [], feed=lambda _: None)
    terminal.close = lambda: None
    actor = interactive.Conversation.__new__(interactive.Conversation)
    actor.home = home
    actor.work = home
    actor.terminal = terminal
    actor.ready = ready
    actor.caller = caller
    actor.relay = None
    actor.interrupted_step = None
    actor.prompt = None
    actor.importing = False
    actor.pending_seed = pending_seed
    actor.input_image_count = 0
    actor.after_planner = None
    actor.model = 'fixture'
    actor.compact = ''
    actor.trust = None
    actor.resume = None
    actor.cursor = -1
    actor.worker_id = 'worker'
    actor.closed = False
    actor._startup_logs = set(startup_logs) if startup_logs is not None else set()
    return actor, master, slave

with tempfile.TemporaryDirectory() as directory:
    home = Path(directory)
    log_dir = home / interactive.TRANSCRIPT.parent / 'log'
    log_dir.mkdir(parents=True)
    # 历史旧日志包含错误，写前失败时必须隔离，不能归因到本轮。
    old_log = log_dir / 'cli-20261210_000001.log'
    old_log.write_bytes(b'E1210 00:00:01.000001 9 errorreport.go:282] agent executor error: generating and executing: Error 503, Message: old, Status: UNAVAILABLE, Details: []\n')

    # 1. wait_ready 阶段取消：记录 pre_write_stage、cli_process_state、pty_pending_input_bytes，不串读旧日志且不调用 _interrupt。
    actor, master, slave = make_actor(home, startup_logs={'cli-20261210_000001.log'})
    try:
        cancelled = Event()
        interrupted = []
        actor._interrupt = lambda: interrupted.append(True)
        diagnostic = interactive.AttemptDiagnostics()
        def cancel_on_advance(until, event):
            event.set()
            raise InputError('request_cancelled')
        actor.terminal.advance = cancel_on_advance
        try:
            actor.ask('写前卡死', time.monotonic() + 5, cancelled, diagnostic=diagnostic)
        except InputError as error:
            assert str(error) == 'request_cancelled'
        else:
            raise AssertionError('应抛出 request_cancelled')
        assert diagnostic.facts['pre_write_stage'] == 'wait_ready'
        assert 'cli_process_state' in diagnostic.facts
        assert diagnostic.facts['pty_pending_input_bytes'] == 0
        assert 'cli_error_log' not in diagnostic.facts
        assert 'prompt_written_ms' not in diagnostic.facts
        assert not interrupted
    finally:
        os.close(slave)
        os.close(master)

    # 2. mcp_list 阶段卡死并带有新进程启动错误日志：记录 ready_ms、pre_write_stage='mcp_list' 与本进程 cli_error_log。
    new_log = log_dir / 'cli-20261210_000002.log'
    new_log.write_bytes(b'E1210 00:00:02.000001 9 input_loop.go:99] SendUserMessage failed: eligibility check failed\n')
    caller = SimpleNamespace(listed=lambda _: False, folder=home)
    actor, master, slave = make_actor(home, caller=caller, startup_logs={'cli-20261210_000001.log'})
    try:
        actor.terminal.recent = interactive.READY
        diagnostic = interactive.AttemptDiagnostics()
        actor.terminal.advance = lambda until, event: (_ for _ in ()).throw(InputError('request_deadline_exceeded'))
        try:
            actor.ask('工具发现卡死', time.monotonic() + 5, Event(), diagnostic=diagnostic)
        except InputError as error:
            assert str(error) == 'request_deadline_exceeded'
        else:
            raise AssertionError('应抛出 request_deadline_exceeded')
        assert diagnostic.facts['pre_write_stage'] == 'mcp_list'
        assert diagnostic.facts['ready_ms'] >= 0
        assert 'mcp_listed_ms' not in diagnostic.facts
        assert diagnostic.facts['error_code'] == 'account_ineligible'
        assert 'eligibility check failed' in diagnostic.facts['cli_error_log']
    finally:
        os.close(slave)
        os.close(master)

    # 3. _resume_seed 阶段的 seed_wait_ready 卡死：记录 ready_ms、history_seed_ms 与 pre_write_stage='seed_wait_ready'。
    actor, master, slave = make_actor(home, startup_logs={'cli-20261210_000001.log', 'cli-20261210_000002.log'},
                                      pending_seed=(0, None, [{'role': 'user', 'text': 'hi'}], []))
    seed_master, seed_slave = os.openpty()
    tty.setraw(seed_slave)
    try:
        actor.terminal.recent = interactive.READY
        seed_terminal = interactive.Terminal.__new__(interactive.Terminal)
        seed_terminal.master = seed_master
        seed_terminal.pending = bytearray()
        seed_terminal.partial = b''
        seed_terminal.recent = b''
        seed_terminal.has_error_card = False
        seed_terminal.process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
        seed_terminal.projection = SimpleNamespace(_visible_rows=lambda: [], feed=lambda _: None)
        seed_terminal.advance = lambda until, event: (_ for _ in ()).throw(InputError('request_cancelled'))
        diagnostic = interactive.AttemptDiagnostics()
        with (patch.object(interactive.tui_native_history, 'seed', return_value=('00000000-0000-4000-8000-000000000099', 1)),
              patch.object(interactive, 'Terminal', return_value=seed_terminal)):
            try:
                actor.ask('导入后就绪卡死', time.monotonic() + 5, Event(), diagnostic=diagnostic)
            except InputError as error:
                assert str(error) == 'request_cancelled'
            else:
                raise AssertionError('应抛出 request_cancelled')
        assert diagnostic.facts['ready_ms'] >= 0
        assert diagnostic.facts['history_seed_ms'] >= 0
        assert diagnostic.facts['pre_write_stage'] == 'seed_wait_ready'
        assert 'cli_process_state' in diagnostic.facts
    finally:
        os.close(seed_slave)
        os.close(seed_master)
        os.close(slave)
        os.close(master)

# 4. TuiSupervisor 在 BeforeSendRejected 发出 rejected 事件时必须携带 tui_diagnostic。
with tempfile.TemporaryDirectory() as root_dir:
    root = Path(root_dir)
    owner = tui_supervisor.TuiSupervisor.__new__(tui_supervisor.TuiSupervisor)
    owner.config = {'account_id': 27, 'environment_id': 'env-27', 'environment_generation': 1,
                    'max_workers': 2, 'proxy_url': None}
    owner.root = root
    owner.sessions = root / 'sessions'
    owner.sessions.mkdir()
    owner.condition = tui_supervisor.threading.Condition()
    owner.diagnostic_lock = tui_supervisor.threading.Lock()
    owner.jobs = {}
    owner.finished = tui_supervisor.deque(maxlen=16)
    owner.receipts = tui_supervisor.OrderedDict()
    owner.controls = {}
    owner.attached = set()
    owner.idle = tui_supervisor.OrderedDict()
    owner.running = 0
    owner.reaping = []
    owner.closed = False
    owner.revision = 'c' * 64
    owner.relay = None
    owner.refresh_snapshot = None
    owner.credential_generation = 1
    owner.credential_identity = b'x' * 32
    owner.pool = SimpleNamespace(acquire=lambda: os.dup(0))
    events = []
    owner.emit = lambda kind, req_id=None, **fields: events.append({'type': kind, 'request_id': req_id, **fields})
    req_id = '00000000-0000-4000-8000-000000000201'
    cancelled = Event()
    value = {
        'request_id': req_id, 'api_token_id': 3, 'account_id': 27,
        'environment_id': 'env-27', 'environment_generation': 1,
        'credential_snapshot': {'account_id': 27, 'credential_generation': 1,
                                'access_token': 'at-1', 'expires_at': int((time.time() + 600) * 1000),
                                'email': 'acct27@example.invalid'},
        'model': 'gemini-3-flash', 'native_model': 'MODEL_GEMINI_3_FLASH',
        'body': {'contents': [{'role': 'user', 'parts': [{'text': '你好'}]}]},
        'generation_config': {}, 'tool_definitions': [], 'current_images': [],
        'prior_history': [], 'history_reminder': '', 'tui_projection': False,
        'messages_history': True, 'capture_enabled': False, 'policy_report': None,
        'agent_system': '', 'applied_reminder': None, 'allow_empty_suggestion': False,
        'history_prompt_key': False, 'prompt_sha256': 'd' * 64, 'plain_input_key': None,
        'requested_safety_settings': [], 'auto_compact_override': '',
    }
    scope = 'e' * 64
    owner.attached.add(scope)
    owner.jobs[req_id] = tui_supervisor.TurnJob(3, cancelled, value, time.monotonic() + 30, scope, owner.revision,
                                                checkpoint_scope=scope)

    class FailingActor:
        compact = ''
        def __init__(self, *args, **kwargs):
            pass
        def alive(self):
            return False
        def close(self):
            pass
        def ask(self, prompt, until, cancel_event, *, diagnostic=None, **kwargs):
            diagnostic.facts['pre_write_stage'] = 'wait_ready'
            diagnostic.facts['cli_process_state'] = 'S'
            cancel_event.set()
            raise InputError('request_cancelled')

    class FailingModule:
        ATTEMPT_DIAGNOSTICS = True
        TRACKS_SUBMISSION = True
        AUTO_COMPACT = True
        TEXT_PROJECTION = False
        TOOL_PROJECTION = False
        Conversation = FailingActor

    owner._execute(value, '你好', time.monotonic() + 30, scope, cancelled, (None, 'builtin', owner.revision, FailingModule(), None))
    rejected = [item for item in events if item['type'] == 'rejected']
    assert len(rejected) == 1 and rejected[0]['before_send'] is True
    assert rejected[0]['tui_diagnostic']['pre_write_stage'] == 'wait_ready'
    assert rejected[0]['tui_diagnostic']['cli_process_state'] == 'S'
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_turn1_first_output_timeout_unstarted_recovers_cleanly(self) -> None:
        """首轮空会话已写 PTY 但原厂未摄入且磁盘无对话档案时，首输出超时恢复为空态防永久 409；若已摄入或有库文件则保留防重保护。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
import json, os, sys, tempfile, time
from pathlib import Path
from threading import Event
from types import SimpleNamespace

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, tui_supervisor
from agy_runtime.contract import InputError


def run_case(*, cli_input=False, create_db=False):
    with tempfile.TemporaryDirectory() as root_dir:
        root = Path(root_dir)
        owner = tui_supervisor.TuiSupervisor.__new__(tui_supervisor.TuiSupervisor)
        owner.config = {'account_id': 27, 'environment_id': 'env-27', 'environment_generation': 1,
                        'max_workers': 2, 'proxy_url': None}
        owner.root = root
        owner.sessions = root / 'sessions'
        owner.sessions.mkdir()
        owner.condition = tui_supervisor.threading.Condition()
        owner.diagnostic_lock = tui_supervisor.threading.Lock()
        owner.jobs = {}
        owner.finished = tui_supervisor.deque(maxlen=16)
        owner.receipts = tui_supervisor.OrderedDict()
        owner.controls = {}
        owner.attached = set()
        owner.idle = tui_supervisor.OrderedDict()
        owner.running = 0
        owner.reaping = []
        owner.closed = False
        owner.revision = 'd' * 64
        owner.relay = None
        owner.refresh_snapshot = None
        owner.credential_generation = 1
        owner.credential_identity = b'y' * 32
        owner.pool = SimpleNamespace(acquire=lambda: os.dup(0))
        events = []
        owner.emit = lambda kind, req_id=None, **fields: events.append({'type': kind, 'request_id': req_id, **fields})
        req_id = '00000000-0000-4000-8000-000000000301'
        cancelled = Event()
        value = {
            'request_id': req_id, 'api_token_id': 3, 'account_id': 27,
            'environment_id': 'env-27', 'environment_generation': 1,
            'credential_snapshot': {'account_id': 27, 'credential_generation': 1,
                                    'access_token': 'at-1', 'expires_at': int((time.time() + 600) * 1000),
                                    'email': 'acct27@example.invalid'},
            'model': 'gemini-3-flash', 'native_model': 'MODEL_GEMINI_3_FLASH',
            'body': {'contents': [{'role': 'user', 'parts': [{'text': '你好'}]}]},
            'generation_config': {}, 'tool_definitions': [], 'current_images': [],
            'prior_history': [], 'history_reminder': '', 'tui_projection': False,
            'messages_history': True, 'capture_enabled': False, 'policy_report': None,
            'agent_system': '', 'applied_reminder': None, 'allow_empty_suggestion': False,
            'history_prompt_key': False, 'prompt_sha256': 'f' * 64, 'plain_input_key': None,
            'requested_safety_settings': [], 'auto_compact_override': '',
            'first_output_timeout': True,
        }
        scope = 'a' * 64
        owner.attached.add(scope)
        owner.jobs[req_id] = tui_supervisor.TurnJob(3, cancelled, value, time.monotonic() + 30, scope, owner.revision,
                                                    checkpoint_scope=scope)

        class TimeoutActor:
            compact = ''
            def __init__(self, image, folder, *args, **kwargs):
                self.home = Path(folder) / 'home'
                self.home.mkdir(parents=True, exist_ok=True)
                self.closed = False
            def alive(self):
                return not self.closed
            def close(self):
                self.closed = True
            def ask(self, prompt, until, cancel_event, *, before_write=None, diagnostic=None, **kwargs):
                if before_write:
                    before_write()
                diagnostic.facts['prompt_written_ms'] = 813
                if cli_input:
                    diagnostic.facts['cli_input_ms'] = 950
                if create_db:
                    conv = self.home / interactive.TRANSCRIPT.parent / 'conversations'
                    conv.mkdir(parents=True, exist_ok=True)
                    (conv / '00000000-0000-4000-8000-000000000999.db').write_bytes(b'sqlite')
                cancel_event.set()
                raise InputError('request_cancelled')

        class TimeoutModule:
            ATTEMPT_DIAGNOSTICS = True
            TRACKS_SUBMISSION = True
            AUTO_COMPACT = True
            TEXT_PROJECTION = False
            TOOL_PROJECTION = False
            Conversation = TimeoutActor

        owner._execute(value, '你好', time.monotonic() + 30, scope, cancelled, (None, 'builtin', owner.revision, TimeoutModule(), None))
        session_json = json.loads((owner.sessions / scope / 'session.json').read_text())
        unresolved_dir = owner.sessions / scope / 'unresolved'
        has_unresolved = unresolved_dir.exists() and any(unresolved_dir.iterdir())
        return session_json, has_unresolved, events

# 1. 正向：首轮未摄入且无对话档案 -> 恢复 phase=empty 且不写 unresolved，同文重试可恢复执行。
state, unresolved, events = run_case(cli_input=False, create_db=False)
assert state['phase'] == 'empty', state
assert not unresolved
assert any(item['type'] == 'job_finalized' for item in events)

# 2. 反向：已观察到 cli_input_ms -> 必须保留 phase=active 防重保护，不能误放行。
state_ingested, _, _ = run_case(cli_input=True, create_db=False)
assert state_ingested['phase'] == 'active', state_ingested

# 3. 反向：磁盘已产生对话数据库 -> 必须保留 phase=active 防重保护，不能误放行。
state_db, _, _ = run_case(cli_input=False, create_db=True)
assert state_db['phase'] == 'active', state_db
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_supervisor_ready_emits_credential_relay_capability(self) -> None:
        """核对 tui_supervisor.main() 在 supervisor_ready 握手按 TokenRelay 可用性声明 tui_credential_relay，
        且未启用受管刷新的工具轮不会误发 native_tui_credential_relay。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
import io, json, sys, tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).parent))
sys.path.insert(1, sys.argv[2])
from agy_runtime import tui_supervisor

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    cfg = root / 'config.json'
    cfg.write_text(json.dumps({
        'account_id': 27,
        'environment_id': 'c491a4ba27a14990b91021804535b3e2',
        'environment_generation': 15,
        'source_sha256': tui_supervisor.interactive.SOURCE_SHA,
        'work_root': str(root / 'work'),
        'session_root': str(root / 'sessions'),
        'binary_path': '/bin/true',
        'max_workers': 1,
        'memory_mib': 0,
    }), encoding='utf-8')
    cfg.chmod(0o600)

    class FakeRelay:
        def close(self):
            pass

    class FakePool:
        def __init__(self, *_a, **_k):
            pass
        def close(self):
            pass

    def capture_ready(relay_factory):
        buf = io.BytesIO()
        stdin = io.BytesIO(json.dumps({'schema_version': 1, 'type': 'shutdown'}).encode() + b'\n')
        fake_stdout = type('S', (), {'buffer': buf})()
        fake_stdin = type('I', (), {'buffer': stdin})()
        with (patch.object(sys, 'argv', ['tui_supervisor.py', '--config', str(cfg)]),
              patch.object(sys, 'stdout', fake_stdout),
              patch.object(sys, 'stdin', fake_stdin),
              patch.object(tui_supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
              patch.object(tui_supervisor, 'ImagePool', FakePool),
              patch.object(tui_supervisor.token_relay, 'TokenRelay', side_effect=relay_factory)):
            assert tui_supervisor.main() == 0
        lines = [json.loads(line) for line in buf.getvalue().decode('utf-8').splitlines() if line.strip()]
        ready = next(ev for ev in lines if ev.get('type') == 'supervisor_ready')
        return ready

    ready_on = capture_ready(lambda *_a, **_k: FakeRelay())
    assert ready_on.get('tui_credential_relay') is True, ready_on
    assert ready_on.get('tui_shadow_session') is True, ready_on

    def fail_relay(*_a, **_k):
        raise OSError('no openssl')
    ready_off = capture_ready(fail_relay)
    assert ready_off.get('tui_credential_relay') is False, ready_off
    assert ready_off.get('tui_shadow_session') is True, ready_off

    # 同时静态校验 native_tui_credential_relay 与 original.relay_enabled 保持同口径
    src = (Path(sys.argv[1]) / 'tui_supervisor.py').read_text(encoding='utf-8')
    assert "{'native_tui_credential_relay': True} if original.relay_enabled else {}" in src
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_hot_wait_auto_parks_before_mcp_timeout_and_preserves_short_ttl(self) -> None:
        """核对热等满 150s 主动停放落盘、不可停放轮次直接收口，以及短 TOOL_WAIT_SECONDS 与进程早退不误停放。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
import json, os, sys, tempfile, time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

sys.path[:0] = sys.argv[1:]
from agy_runtime import tui_supervisor

assert tui_supervisor.MCP_HOT_WAIT_SECONDS == 150


def run_hot_wait(*, messages_history=True, scoped=True, tool_name='Bash', hot_wait=0.06, tool_wait=3600,
                 expire_offset_sec=600, actor_dies_early=False, number=701):
    with tempfile.TemporaryDirectory() as root_dir:
        root = Path(root_dir)
        owner = tui_supervisor.TuiSupervisor.__new__(tui_supervisor.TuiSupervisor)
        owner.config = {'account_id': 27, 'environment_id': 'env-27', 'environment_generation': 1,
                        'max_workers': 2, 'proxy_url': None}
        owner.root = root
        owner.sessions = root / 'sessions'
        owner.sessions.mkdir()
        owner.condition = tui_supervisor.threading.Condition()
        owner.diagnostic_lock = tui_supervisor.threading.Lock()
        owner.jobs = {}
        owner.finished = tui_supervisor.deque(maxlen=16)
        owner.receipts = tui_supervisor.OrderedDict()
        owner.controls = {}
        owner.attached = set()
        owner.idle = tui_supervisor.OrderedDict()
        owner.running = 0
        owner.reaping = []
        owner.closed = False
        owner.revision = 'd' * 64
        owner.relay = None
        owner.refresh_snapshot = None
        owner.credential_generation = 1
        owner.credential_identity = b'y' * 32
        owner.pool = SimpleNamespace(acquire=lambda: os.dup(0))
        events = []
        owner.emit = lambda kind, req_id=None, **fields: events.append({'type': kind, 'request_id': req_id, **fields})

        req_id = str(UUID(int=number))
        cancelled = Event()
        tools = [{'name': tool_name, 'description': '执行工具', 'inputSchema': {'type': 'object'}}]
        call = {'id': 'call-1', 'name': tool_name, 'args': {'command': 'sleep 200'}}
        contents = [{'role': 'user', 'parts': [{'text': '运行耗时命令'}]}]
        expires_at = int((time.time() + expire_offset_sec) * 1000)
        value = {
            'request_id': req_id, 'api_token_id': 3, 'account_id': 27,
            'environment_id': 'env-27', 'environment_generation': 1,
            'credential_snapshot': {'account_id': 27, 'credential_generation': 1,
                                    'access_token': 'at-1', 'expires_at': expires_at,
                                    'email': 'acct27@example.invalid'},
            'model': 'gemini-3-flash', 'native_model': 'MODEL_GEMINI_3_FLASH',
            'body': {'contents': contents},
            'input_prefix': (1, tui_supervisor._history_key(contents)),
            'generation_config': {}, 'tool_definitions': tools, 'current_images': [],
            'prior_history': [], 'history_reminder': '', 'tui_projection': False,
            'messages_history': messages_history, 'capture_enabled': False, 'policy_report': None,
            'agent_system': '', 'agent_system_sha256': None, 'applied_reminder': None,
            'effective_progress_prompt': None, 'effective_subagent_prompt': None,
            'allow_empty_suggestion': False, 'history_prompt_key': False,
            'prompt_sha256': 'f' * 64, 'plain_input_key': None,
            'requested_safety_settings': [], 'auto_compact_override': '',
        }
        scope = f'{number:064x}' if scoped else None
        if scope:
            owner.attached.add(scope)
        owner.jobs[req_id] = tui_supervisor.TurnJob(3, cancelled, value, time.monotonic() + 30, scope, owner.revision,
                                                    checkpoint_scope=scope)
        created = []

        class ToolActor:
            compact = ''
            def __init__(self, image, folder, *args, **kwargs):
                self.home = Path(folder) / 'home'
                self.home.mkdir(parents=True, exist_ok=True)
                self.closed = False
                self.tools = tools
                self._alive_checks = 0
                created.append(self)

            def alive(self):
                self._alive_checks += 1
                if actor_dies_early and self._alive_checks >= 1:
                    return False
                return not self.closed

            def close(self):
                self.closed = True

            def ask(self, prompt, until, cancel_event, *, before_write=None, diagnostic=None, **kwargs):
                if before_write:
                    before_write()
                return {
                    'session': '42f70455-8f39-485a-9ccc-e2ce30be7aa5',
                    'worker_id': 'worker-1',
                    'step': 2,
                    'text': '',
                    'usage': {},
                    'calls': [call],
                }

        class ToolModule:
            ATTEMPT_DIAGNOSTICS = True
            TRACKS_SUBMISSION = True
            AUTO_COMPACT = True
            TEXT_PROJECTION = False
            TOOL_PROJECTION = False
            TOOL_TEXT_FOLLOWUP = True
            Conversation = ToolActor

        started = time.monotonic()
        with (patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', hot_wait),
              patch.object(tui_supervisor, 'TOOL_WAIT_SECONDS', tool_wait)):
            owner._execute(value, '运行耗时命令', time.monotonic() + 30, scope, cancelled,
                           (None, 'builtin', owner.revision, ToolModule(), None))
        elapsed = time.monotonic() - started
        state_file = (owner.sessions / scope / 'session.json') if scope else None
        state = json.loads(state_file.read_text()) if state_file and state_file.is_file() else None
        return state, events, created[0], elapsed, expires_at


# 1. 正向：Messages 与带会话作用域的 Gemini 可停放轮次到达 MCP_HOT_WAIT_SECONDS 上限时均主动停放并落盘 parked_tool。
for messages_flag, number in ((True, 701), (False, 705)):
    state, events, actor, elapsed, expires_at = run_hot_wait(messages_history=messages_flag, hot_wait=0.06, tool_wait=3600, number=number)
    assert actor.closed is True
    assert elapsed < 1.5, elapsed
    pending = next(item['event'] for item in events if item['type'] == 'native_event' and item['event'].get('native_tool_pending'))
    assert pending['tool_wait_expires_at_ms'] == expires_at
    assert state is not None and state['phase'] == 'empty' and 'parked_tool' in state
    assert state['parked_tool']['calls'] == [{'id': 'call-1', 'name': 'Bash', 'args': {'command': 'sleep 200'}}]
    assert state['parked_tool']['expires_at_ms'] == expires_at
    finalized = next(item for item in events if item['type'] == 'job_finalized')
    assert finalized['status'] == 'completed' and finalized['history_closed']['request_id'] == str(UUID(int=number))
    assert finalized['tui_diagnostic']['tool_park_reason'] == 'hot_wait'

# 2. 反向：不可停放轮次（无会话作用域或含 WebSearch 原生搜索）到热等上限后直接按 tool_completion_failed 收口并关闭热进程，不落盘 parked_tool。
for case_kwargs in (
    {'messages_history': False, 'scoped': False, 'number': 702},
    {'messages_history': True, 'tool_name': 'WebSearch', 'number': 706},
):
    state2, events2, actor2, elapsed2, _ = run_hot_wait(hot_wait=0.06, tool_wait=3600, **case_kwargs)
    assert actor2.closed is True
    assert elapsed2 < 1.5, elapsed2
    assert state2 is None or 'parked_tool' not in state2
    assert any(item['type'] == 'native_event' and item['event'].get('code') == 'tool_completion_failed' for item in events2)
    assert next(item for item in events2 if item['type'] == 'job_finalized')['status'] == 'error'

# 3. 兼容：TOOL_WAIT_SECONDS 低于 MCP_HOT_WAIT_SECONDS（既有超时单测场景）时原工具轮自身到期，不误触发主动停放。
state3, events3, actor3, elapsed3, _ = run_hot_wait(messages_history=True, hot_wait=150, tool_wait=0.06, number=703)
assert actor3.closed is True
assert elapsed3 < 1.5, elapsed3
assert state3 is None or 'parked_tool' not in state3
assert any(item['type'] == 'native_event' and item['event'].get('code') == 'tool_completion_failed' for item in events3)

# 4. 反向：热进程在未到 hot_until 前异常退出时立即退出循环且不得误触发主动停放。
state4, events4, actor4, elapsed4, _ = run_hot_wait(messages_history=True, hot_wait=2.0, tool_wait=3600,
                                                    actor_dies_early=True, number=704)
assert actor4.closed is True
assert elapsed4 < 1.0, elapsed4
assert state4 is None or 'parked_tool' not in state4
assert any(item['type'] == 'native_event' and item['event'].get('code') == 'tool_completion_failed' for item in events4)
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_deliver_aborts_on_expired_native_tool_turn(self) -> None:
        """核对 CallerTools._bind 记录步号、native_turn_expired 只读判定及 Conversation._deliver 投递前中止防线。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive
from agy_runtime.contract import InputError
from agy_runtime.tui_caller_stdio import publish
from agy_runtime.tui_caller_tools import CallerTools, MCP_PREFIX

definitions = [
    {'name': 'Read', 'description': '读文件', 'inputSchema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}},
]


def field(tag, value):
    size = len(value)
    length = bytearray()
    while size >= 128:
        length.append(size & 127 | 128)
        size >>= 7
    return tag + length + bytes([size]) + value


def raw_call(identity, name, arguments):
    return (field(b'\x0a', identity.encode()) + field(b'\x12', name.encode())
            + field(b'\x1a', json.dumps(arguments, ensure_ascii=False).encode()))


def setup_bound_caller(root, *, step_status=8):
    home = root / 'home'
    home.mkdir(parents=True, exist_ok=True)
    caller = CallerTools(root, definitions)
    session, trajectory = str(uuid4()), str(uuid4())
    database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
    database.parent.mkdir(parents=True)
    read_full = MCP_PREFIX + 'Read'
    planned = raw_call('c-1', read_full, {'file_path': '/a'})
    with closing(sqlite3.connect(database)) as db:
        db.executescript('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_format INTEGER, '
                         'status INTEGER, metadata BLOB, step_payload BLOB); '
                         'CREATE TABLE trajectory_meta (cascade_id TEXT, trajectory_id TEXT);')
        db.execute('INSERT INTO trajectory_meta VALUES (?, ?)', (session, trajectory))
        db.execute('INSERT INTO steps VALUES (0, 15, 0, 3, NULL, ?)',
                   (field(b'\xa2\x01', field(b'\x3a', planned)),))
        db.execute('INSERT INTO steps VALUES (2, 132, 0, ?, ?, NULL)', (step_status, field(b'\x22', planned)))
        db.commit()
    call_path = caller.folder / 'call-one'
    publish(call_path, {
        'name': 'Read',
        'arguments': {'file_path': '/a'},
        '_meta': {'antigravity.google/conversation_id': session,
                  'antigravity.google/root_conversation_id': session,
                  'progressToken': f'{trajectory}:2'},
    })
    observed = caller.observe(home, {'session': session, 'step': 0,
                                     'native_calls': [{'name': read_full, 'args': {'file_path': '/a'}}]})
    assert observed == [{'id': 'c-1', 'name': 'Read', 'args': {'file_path': '/a'}}]
    assert caller.batch['step_indices'] == {0: 2}
    return home, database, session, caller, call_path


with TemporaryDirectory() as tmp:
    # 1. native_turn_expired 正反校验：运行中为 False、锁忙静默 False、步终结(3/4/7)/后续 step_type=15/转录后续 PLANNER_RESPONSE 为 True。
    home, database, session, caller, call_path = setup_bound_caller(Path(tmp) / 'case1', step_status=8)
    try:
        assert caller.native_turn_expired(home, None, 0) is False
        assert caller.native_turn_expired(home, session, None) is False
        assert caller.native_turn_expired(home, 'not-a-uuid', 0) is False
        assert caller.native_turn_expired(home, session, 0) is False

        with closing(sqlite3.connect(database)) as writer:
            writer.execute('BEGIN EXCLUSIVE')
            try:
                assert caller.native_turn_expired(home, session, 0) is False
            finally:
                writer.rollback()

        for terminal_status in (3, 4, 7):
            with closing(sqlite3.connect(database)) as db:
                db.execute('UPDATE steps SET status=? WHERE idx=2', (terminal_status,))
                db.commit()
            assert caller.native_turn_expired(home, session, 0) is True

        # 已写入回复（进入 handled）的调用步变 DONE 不应误报过期。
        caller.handled.add(call_path)
        assert caller.native_turn_expired(home, session, 0) is False
        caller.handled.remove(call_path)

        with closing(sqlite3.connect(database)) as db:
            db.execute('UPDATE steps SET status=8 WHERE idx=2')
            db.execute('INSERT INTO steps VALUES (3, 15, 0, 8, NULL, NULL)')
            db.commit()
        assert caller.native_turn_expired(home, session, 0) is True

        with closing(sqlite3.connect(database)) as db:
            db.execute('DELETE FROM steps WHERE idx=3')
            db.commit()
        transcript = home / interactive.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
        transcript.parent.mkdir(parents=True)
        # 不完整行（无换行尾）不误判；完整后续 PLANNER_RESPONSE 行触发 True。
        transcript.write_text(json.dumps({'step_index': 3, 'type': 'PLANNER_RESPONSE'}), encoding='utf-8')
        assert caller.native_turn_expired(home, session, 0) is False
        transcript.write_text(json.dumps({'step_index': 3, 'type': 'PLANNER_RESPONSE'}) + '\n', encoding='utf-8')
        assert caller.native_turn_expired(home, session, 0) is True
    finally:
        caller.close()

    # 2. Conversation._deliver 进入循环前发现已超时：不写 reply-*、不调 on_delivered，抛 native_tool_wait_expired。
    home2, database2, session2, caller2, _ = setup_bound_caller(Path(tmp) / 'case2')
    try:
        # 先取得真实绑定，再让执行步在结果返回以前进入 ERROR。
        with closing(sqlite3.connect(database2)) as db:
            db.execute('UPDATE steps SET status=7 WHERE idx=2')
            db.commit()
        actor = interactive.Conversation.__new__(interactive.Conversation)
        actor.home, actor.resume, actor.after_planner = home2, session2, 0
        actor.page_reader, actor.planned_calls, actor.caller = None, None, caller2
        advance = Mock()
        actor.terminal = SimpleNamespace(advance=advance)
        on_delivered = Mock()
        try:
            actor._deliver([{'id': 'c-1', 'name': 'Read', 'response': {'content': 'ok'}}], None, Event(), on_delivered)
        except InputError as error:
            assert str(error) == 'agy_tui_native_tool_mismatch'
            assert error.diagnostic_code == 'native_tool_wait_expired'
            diag = interactive.AttemptDiagnostics()
            diag.failure(error)
            assert diag.facts['error_code'] == 'native_tool_wait_expired'
        else:
            raise AssertionError('已超时原生步未被投递前防线拦截')
        assert list(caller2.folder.glob('reply-*')) == []
        on_delivered.assert_not_called()
        advance.assert_not_called()
    finally:
        caller2.close()

    # 3. Conversation._deliver 循环中（advance 期间）原厂步超时：在 caller.deliver() 写 reply-* 前中止。
    home3, database3, session3, caller3, _ = setup_bound_caller(Path(tmp) / 'case3', step_status=8)
    try:
        actor = interactive.Conversation.__new__(interactive.Conversation)
        actor.home, actor.resume, actor.after_planner = home3, session3, 0
        actor.page_reader, actor.planned_calls, actor.caller = None, None, caller3

        def expire_during_advance(*_args):
            with closing(sqlite3.connect(database3)) as db:
                db.execute('UPDATE steps SET status=7 WHERE idx=2')
                db.commit()

        actor.terminal = SimpleNamespace(advance=expire_during_advance)
        on_delivered = Mock()
        try:
            actor._deliver([{'id': 'c-1', 'name': 'Read', 'response': {'content': 'ok'}}], None, Event(), on_delivered)
        except InputError as error:
            assert str(error) == 'agy_tui_native_tool_mismatch'
            assert error.diagnostic_code == 'native_tool_wait_expired'
        else:
            raise AssertionError('循环内过期的原生步未被拦截')
        assert list(caller3.folder.glob('reply-*')) == []
        on_delivered.assert_not_called()
    finally:
        caller3.close()

    # 4. 正常交付竞态保护：全部 reply-* 已写出、仅等 sent-* 时原厂立即落库新 PLANNER_RESPONSE 不得误杀。
    home4, database4, session4, caller4, _ = setup_bound_caller(Path(tmp) / 'case4', step_status=8)
    try:
        actor = interactive.Conversation.__new__(interactive.Conversation)
        actor.home, actor.resume, actor.after_planner = home4, session4, 0
        actor.page_reader, actor.planned_calls, actor.caller = None, None, caller4
        ticks = [0]

        def simulate_stdio_flush(*_args):
            ticks[0] += 1
            if ticks[0] == 2:
                with closing(sqlite3.connect(database4)) as db:
                    db.execute('UPDATE steps SET status=3 WHERE idx=2')
                    db.execute('INSERT INTO steps VALUES (3, 15, 0, 8, NULL, NULL)')
                    db.commit()
                publish(caller4.folder / 'sent-one', True)

        actor.terminal = SimpleNamespace(advance=simulate_stdio_flush)
        on_delivered = Mock()
        actor._deliver([{'id': 'c-1', 'name': 'Read', 'response': {'content': 'ok'}}], None, Event(), on_delivered)
        assert (caller4.folder / 'reply-one').is_file()
        on_delivered.assert_called_once()
        assert caller4.batch is None
    finally:
        caller4.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_caller_tools_observe_fails_fast_on_invalid_or_locally_rejected_calls(self) -> None:
        """核对调用声明、非法参数及本地 INVALID 和 ERROR 的分流。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive
from agy_runtime.contract import InputError
from agy_runtime.tui_caller_tools import CallerTools, MCP_PREFIX

definitions = [
    {'name': 'Read', 'description': '读文件', 'inputSchema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}},
]


def field(tag, value):
    size = len(value)
    length = bytearray()
    while size >= 128:
        length.append(size & 127 | 128)
        size >>= 7
    return tag + length + bytes([size]) + value


def raw_call(identity, name, arguments):
    return (field(b'\x0a', identity.encode()) + field(b'\x12', name.encode())
            + field(b'\x1a', json.dumps(arguments, ensure_ascii=False).encode()))


with TemporaryDirectory() as tmp:
    home = Path(tmp) / 'home'
    home.mkdir()
    caller = CallerTools(Path(tmp), definitions)
    try:
        session = str(uuid4())
        read_full = MCP_PREFIX + 'Read'

        # 1. 无 call-* 文件时，未声明工具、非法参数结构、非 dict 条目均应立刻抛 agy_tui_native_tool_mismatch。
        for bad_calls, expected_code in (
            ([{'name': 'run_command', 'args': {'command': 'ls'}}], 'native_tool_declaration'),
            ([{'name': MCP_PREFIX + 'Unknown', 'args': {}}], 'native_tool_declaration'),
            ([{'name': read_full, 'args': 'not-a-dict'}], 'native_tool_arguments'),
            (['not-a-dict'], 'native_tool_plan'),
        ):
            try:
                caller.observe(home, {'session': session, 'step': 0, 'native_calls': bad_calls})
            except InputError as error:
                assert str(error) == 'agy_tui_native_tool_mismatch', str(error)
                assert error.diagnostic_code == expected_code, (error.diagnostic_code, expected_code)
            else:
                raise AssertionError(f'非法工具计划未在无 call-* 时速失败：{expected_code}')

        database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
        database.parent.mkdir(parents=True)
        planned_internal = raw_call('int-1', 'manage_task', {'status': 'running'})
        planned_external = raw_call('ext-1', read_full, {'file_path': '/x'})
        answer = {
            'session': session,
            'step': 0,
            'native_calls': [
                {'name': 'manage_task', 'args': {'status': 'running'}},
                {'name': read_full, 'args': {'file_path': '/x'}},
            ],
        }
        with closing(sqlite3.connect(database)) as db:
            db.executescript('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_format INTEGER, '
                             'status INTEGER, metadata BLOB, step_payload BLOB); '
                             'CREATE TABLE trajectory_meta (cascade_id TEXT);')
            db.execute('INSERT INTO trajectory_meta VALUES (?)', (session,))
            db.execute('INSERT INTO steps VALUES (0, 15, 0, 3, NULL, ?)',
                       (field(b'\xa2\x01', field(b'\x3a', planned_internal) + field(b'\x3a', planned_external)),))
            # 2. 负例：仅内置工具在本地报错(status=7)而外部工具尚未派发，不得误判为外部拒调。
            db.execute('INSERT INTO steps VALUES (1, 132, 0, 7, ?, NULL)', (field(b'\x22', planned_internal),))
            # 3. 负例：外部工具处于运行中(status=8)且尚无 call-*，返回 None 继续等待。
            db.execute('INSERT INTO steps VALUES (2, 132, 0, 8, ?, NULL)', (field(b'\x22', planned_external),))
            db.commit()
        assert caller.observe(home, answer) is None

        # 4. 所有外部调用已明确作废时允许原生继续。ERROR 仍按已可能送达处理。
        for rejected_status in (4, 7):
            with closing(sqlite3.connect(database)) as db:
                db.execute('UPDATE steps SET status=? WHERE idx=2', (rejected_status,))
                db.commit()
            if rejected_status == 4:
                assert caller.observe(home, answer) is None and caller.batch is None
                continue
            try:
                caller.observe(home, answer)
            except InputError as error:
                assert str(error) == 'agy_tui_native_tool_mismatch'
                assert error.diagnostic_code == 'native_tool_rejected_locally'
                diag = interactive.AttemptDiagnostics()
                diag.failure(error)
                assert diag.facts['error_code'] == 'native_tool_rejected_locally'
            else:
                raise AssertionError(f'本地拒调 status={rejected_status} 未触发速失败')

        # 5. 负例：库被写锁独占时静默返回 None 不崩溃。
        with closing(sqlite3.connect(database)) as writer:
            writer.execute('BEGIN EXCLUSIVE')
            try:
                assert caller.observe(home, answer) is None
            finally:
                writer.rollback()
    finally:
        caller.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_invalid_tool_steps_keep_receipt_order_and_history(self) -> None:
        """用原生计划、执行库和信箱验证作废后纠正、混批与不可重投边界。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive
from agy_runtime.contract import InputError
from agy_runtime.tui_caller_stdio import publish
from agy_runtime.tui_caller_tools import CallerTools, MCP_PREFIX

def field(tag, value):
    size = len(value)
    length = bytearray()
    while size >= 128:
        length.append(size & 127 | 128)
        size >>= 7
    return tag + length + bytes([size]) + value

def raw(call):
    return (field(b'\x0a', call['id'].encode()) + field(b'\x12', call['name'].encode())
            + field(b'\x1a', json.dumps(call['args']).encode()))

def plan(step, calls, text=''):
    payload = field(b'\xa2\x01', b''.join(field(b'\x3a', raw(c)) for c in calls))
    db.execute('INSERT INTO steps VALUES (?,15,0,3,NULL,?)', (step, payload))
    native = [dict(name=c['name'], args=c['args']) for c in calls]
    log(dict(step_index=step, type='PLANNER_RESPONSE', source='MODEL', status='DONE', model='m',
             content=text, tool_calls=native, input_tokens=1, cache_read_tokens=2, output_tokens=5))
    return {'session': session, 'step': step, 'native_calls': native}, sha256(payload).hexdigest()

def execute(step, call, status):
    db.execute('INSERT OR REPLACE INTO steps VALUES (?,132,0,?,?,NULL)', (step, status, field(b'\x22', raw(call))))
    db.commit()

def mailbox(step, args):
    publish(caller.folder / f'call-{step}', {'name': 'Read', 'arguments': args, '_meta': {
        'antigravity.google/conversation_id': session, 'antigravity.google/root_conversation_id': session,
        'progressToken': f'{trajectory}:{step}'}})

def log(row):
    with transcript.open('a') as stream:
        print(json.dumps(row), file=stream)

def commit(calls, steps):
    caller.accept([dict(name=c['name'], id=c['id'], response={'result': '唯一结果'}) for c in calls])
    assert caller.deliver() is False
    for step in steps:
        assert (caller.folder / f'reply-{step}').is_file()
        publish(caller.folder / f'sent-{step}', True)
    assert caller.deliver() and caller.batch is None

def reject(action, message):
    try:
        action()
    except InputError as error:
        assert str(error) == message, str(error)
    else:
        raise AssertionError(message)

with TemporaryDirectory() as tmp:
    root = Path(tmp)
    home = root / 'home'
    session, trajectory = str(uuid4()), str(uuid4())
    transcript = home / interactive.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    transcript.parent.mkdir(parents=True)
    database = home / interactive.TRANSCRIPT.parent / 'conversations' / (session + '.db')
    database.parent.mkdir()
    caller = CallerTools(root, [{'name':'Read','description':'合成读取','inputSchema':{'type':'object'}}])
    full = MCP_PREFIX + 'Read'
    old = dict(id='old', name=full, args={'file_path':'/old'})
    wrong = dict(id='wrong', name=MCP_PREFIX+'call_mcp_tool', args={'ServerName':'flowercaller','ToolName':'Read'})
    bad = dict(id='corrected', name=full, args={'file_path':'/new'})
    good = dict(bad, args={**bad['args'], 'toolSummary':'原生摘要'})
    builtin = dict(id='internal', name='list_resources', args={'ServerName':'flowercaller'})
    log(dict(step_index=0, type='USER_INPUT', source='USER_EXPLICIT', status='DONE',
             content='<USER_REQUEST>\n合成问题\n</USER_REQUEST>\n'))
    with closing(sqlite3.connect(database)) as db:
        db.executescript('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_format INTEGER, '
                         'status INTEGER, metadata BLOB, step_payload BLOB); '
                         'CREATE TABLE trajectory_meta (cascade_id TEXT, trajectory_id TEXT);')
        db.execute('INSERT INTO trajectory_meta VALUES (?, ?)', (session, trajectory))
        initial, _ = plan(1, [old])
        execute(2, old, 8)
        mailbox(2, old['args'])
        # 缺原生摘要时不提前展示。合法信箱确认后仍交付，旧工具只回复一次。
        assert caller.live_call(raw(old)) is None
        assert caller.live_call(raw(dict(old, args={'Arguments':{'toolSummary':'业务参数'}}))) is None
        shown = caller.observe(home, initial)
        assert shown == [dict(id='old', name='Read', args=old['args'])]
        commit(shown, [2])
        execute(2, old, 3)
        stale, _ = plan(3, [bad], '中间')
        execute(4, bad, 8)
        def answer(**opts):
            return interactive._answer(home, session, -1, '合成问题', 'm', after_planner=1, caller=caller, **opts)[1]
        assert answer()['step'] == 3
        # 纠正信箱先于 4 的终态、5 的计划、6 的执行步和纠正转录抵达。相同 ID 归属到新步骤。
        mailbox(6, good['args'])
        assert caller.observe(home, stale) is None and caller.batch is None
        execute(4, bad, 4)
        assert caller.observe(home, stale) is None and answer() is None
        reject(lambda: answer(published_tool_step=3), 'agy_tui_stream_mismatch')
        corrected, _ = plan(5, [good], '纠正')
        execute(6, good, 8)
        assert caller.observe(home, stale) is None and caller.batch is None
        response = answer()
        assert response['step'] == 5 and response['text'] == '中间纠正'
        assert response['usage'] == {'promptTokenCount':6,'cachedContentTokenCount':4} and response['output_tokens']==10
        shown = caller.observe(home, response)
        assert shown == [dict(id='corrected', name='Read', args=bad['args'])]
        commit(shown, [6])
        assert {p.name for p in caller.folder.glob('reply-*')} == {'reply-2','reply-6'}
        execute(6, good, 3)
        # 仅在新一轮内核对内置回执及作废调用，之前已完成的工具不再计费。
        transcript.write_text('')
        log(dict(step_index=7, type='USER_INPUT', source='USER_EXPLICIT', status='DONE',
                 content='<USER_REQUEST>\n下一问\n</USER_REQUEST>\n'))
        mixed, _ = plan(8, [builtin, wrong], '提示')
        execute(9, builtin, 7)
        # 原生校验尚未给出外部槽位的结论，不能提前把这一步当成声明失败。
        assert caller.observe(home, mixed) is None
        execute(10, wrong, 4)
        plan(11, [], '回答')
        db.commit()
        final = interactive._answer(home, session, 6, '下一问', 'm', caller=caller)[1]
        assert final['text']=='提示回答' and final['output_tokens']==10 and final['usage']['promptTokenCount']==6
        checkpoint = dict(phase='ready',session=session,step=11,model='m')
        interactive.verify_history(root, checkpoint, ['下一问','提示回答'])
        for status in (7, 3, 8):
            execute(10, wrong, status)
            reject(lambda: interactive._answer(home,session,6,'下一问','m'), 'agy_tui_unverified_answer')
        execute(10, dict(wrong, id='drift'), 4)
        reject(lambda: interactive._answer(home,session,6,'下一问','m'), 'agy_tui_unverified_answer')
        execute(10, wrong, 4)
        execute(9, dict(builtin, args={'ServerName':'other'}), 7)
        reject(lambda: interactive._answer(home,session,6,'下一问','m'), 'agy_tui_unverified_answer')
        # 不论作废项位置，保留全部有效调用，下一笔串行工具尚未进入信箱也不能丢弃。
        for step, position in ((12,0),(16,1)):
            valid = dict(good,id=f'valid-{step}')
            calls = [valid]
            calls.insert(position,dict(wrong,id=f'invalid-{step}'))
            original, digest = plan(step,calls)
            for i,c in enumerate(calls):
                execute(step+1+i,c,8)
            accepted_step = step+2-position
            mailbox(accepted_step,valid['args'])
            assert caller.observe(home, original) is None and caller.batch is None
            execute(step+1+position,calls[position],4)
            shown = caller.observe(home, original)
            assert [c['id'] for c in shown]==[valid['id']] and caller.batch['planner_sha256']==digest
            assert caller.batch['step_indices']=={0:accepted_step}
            commit(shown,[accepted_step])
        first,last = dict(good,id='first'),dict(good,id='last')
        group,_ = plan(20,[first,wrong,last])
        execute(21,first,8)
        execute(22,wrong,4)
        mailbox(21,first['args'])
        shown = caller.observe(home,group)
        assert [c['id'] for c in shown]==['first','last']
        caller.accept([dict(name=c['name'],id=c['id'],response={'result':c['id']}) for c in shown])
        assert caller.deliver() is False and (caller.folder/'reply-21').exists()
        publish(caller.folder/'sent-21',True)
        execute(23,last,8)
        mailbox(23,last['args'])
        assert caller.deliver() is False and (caller.folder/'reply-23').exists()
        publish(caller.folder/'sent-23',True)
        assert caller.deliver() and not (caller.folder/'reply-22').exists()
        # 外部工具本身就以 call_mcp_tool 为业务名时，原生前缀和真实信箱仍应生效。
        caller.close()
        caller = CallerTools(root, [{'name':'call_mcp_tool','description':'同名业务工具','inputSchema':{'type':'object'}}])
        alias = dict(wrong,id='business')
        same_name,_ = plan(24,[alias])
        execute(25,alias,8)
        publish(caller.folder / 'call-25', {'name':'call_mcp_tool','arguments':alias['args'],'_meta':{
            'antigravity.google/conversation_id':session,'antigravity.google/root_conversation_id':session,
            'progressToken':trajectory+':25'}})
        shown = caller.observe(home,same_name)
        assert shown == [dict(id='business',name='call_mcp_tool',args=alias['args'])]
        commit(shown,[25])
        # 转录错把第二项记成内置工具。原计划中第二项仍在执行，不能判为整批作废。
        pending, _ = plan(27, [wrong, good])
        execute(28, wrong, 4)
        execute(29, good, 8)
        shifted = [pending['native_calls'][0], dict(name='manage_task', args={})]
        for mailbox_owner in (None, caller):
            assert not interactive.locally_invalid_plan(home, session, 27, shifted, mailbox_owner)
            assert not interactive._ToolProgress().consume(home, session, 27, shifted, '', mailbox_owner)
    caller.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_normal_turn_empty_model_output_retry_and_grace(self) -> None:
        """核对普通轮次兼容原厂 1.5.20 EMPTY_MODEL_OUTPUT_ERROR 自动重试及 _wait 有界宽限收口。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive
from agy_runtime.contract import InputError

assert interactive.EMPTY_OUTPUT_RETRY_GRACE_SECONDS == 2.0

prompt, model = '普通问答', 'gemini-4-neon'
session = '42f70455-8f39-485a-9ccc-e2ce30be7aa5'
user_row = {'step_index': 1, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
            'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n'}
empty_planner = {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                 'model': model, 'input_tokens': 30, 'cache_read_tokens': 10, 'output_tokens': 0}
empty_error = {'step_index': 3, 'type': 'ERROR_MESSAGE', 'source': 'SYSTEM', 'status': 'DONE',
               'error': interactive.EMPTY_MODEL_OUTPUT_ERROR}
retry_text = {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
              'model': model, 'content': '重试后的正文', 'input_tokens': 35, 'cache_read_tokens': 15, 'output_tokens': 8}
retry_tool = {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
              'model': model, 'content': '', 'tool_calls': [{'name': 'mcp_flowercaller_Read', 'args': {'file_path': '/a'}}],
              'input_tokens': 20, 'cache_read_tokens': 5, 'output_tokens': 4}

with TemporaryDirectory() as tmp:
    home = Path(tmp)
    archive = home / interactive.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    archive.parent.mkdir(parents=True)

    def write_rows(*rows):
        archive.write_text(''.join(json.dumps(row) + '\n' for row in (user_row, *rows)), encoding='utf-8')

    def read(*rows, allow=False):
        write_rows(*rows)
        return interactive._answer(home, session, 0, prompt, model, allow_empty_suggestion=allow)

    # 1. 正向：普通轮次遇到空 PLANNER_RESPONSE + 紧邻 EMPTY_MODEL_OUTPUT_ERROR 正在重试时返回 None，不报错。
    owner, ans, projectable, ustep, _ = read(empty_planner, empty_error)
    assert owner == session and ans is None and projectable is False and ustep == 1

    # 2. 正向：原厂后续重试产出正文（含连续两次空输出重试）时正常收口并累计各步用量。
    _, ans_once, projectable_once, _, _ = read(empty_planner, empty_error, retry_text)
    assert ans_once['text'] == '重试后的正文' and ans_once['step'] == 4 and projectable_once is False
    assert ans_once['usage'] == {'promptTokenCount': 90, 'cachedContentTokenCount': 25}
    assert ans_once['output_tokens'] == 8

    _, ans_twice, _, _, _ = read(
        empty_planner, empty_error,
        {**empty_planner, 'step_index': 4},
        {**empty_error, 'step_index': 5},
        {**retry_text, 'step_index': 6},
    )
    assert ans_twice['text'] == '重试后的正文' and ans_twice['step'] == 6
    assert ans_twice['usage'] == {'promptTokenCount': 130, 'cachedContentTokenCount': 35}

    # 3. 正向：原厂后续重试产出工具调用时正常保留 native_calls 与累计用量。
    _, ans_tool, _, _, _ = read(empty_planner, empty_error, retry_tool)
    assert ans_tool['native_calls'] == retry_tool['tool_calls']
    assert ans_tool['usage'] == {'promptTokenCount': 65, 'cachedContentTokenCount': 15}

    # 3b. 正向：前序 status='ERROR' 重试步缺少 input_tokens/cache_read_tokens 时，不清空成功步的缓存读数与输入计数。
    error_no_usage = {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'ERROR',
                      'model': model, 'error': 'transient upstream 503'}
    retry_notice = {'step_index': 3, 'type': 'ERROR_MESSAGE', 'source': 'SYSTEM', 'status': 'DONE',
                    'error': 'retrying'}
    _, ans_after_err, _, _, _ = read(error_no_usage, retry_notice, retry_text)
    assert ans_after_err['usage'] == {'promptTokenCount': 50, 'cachedContentTokenCount': 15}
    assert ans_after_err['output_tokens'] == 8

    # 3c. 正向：verify_restored 遇到 glog 延迟刷盘（第 2 次 advance 才写入 Resuming conversation）时宽限恢复而非误杀。
    log_dir = home / interactive.TRANSCRIPT.parent / 'log'
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / 'cli-20261212_000001.log'
    log_file.write_bytes(b'I1212 00:00:01.000000 1 main.go:1] starting\\n')
    flush_actor = interactive.Conversation.__new__(interactive.Conversation)
    flush_actor.home, flush_actor.work, flush_actor.resume, flush_actor.cursor = home, home, session, 0
    flush_actor.model, flush_actor.worker_id, flush_actor.ready = model, 'worker-flush', False
    flush_actor.verify_restored, flush_actor.caller = True, None
    flush_actor.interrupted_step, flush_actor.prompt = None, None
    flush_actor.importing, flush_actor.pending_seed, flush_actor.input_image_count = False, None, 0
    flush_actor.after_planner, flush_actor.page_reader, flush_actor.relay = None, None, None
    flush_actor._startup_logs = set()
    flush_polls = [0]

    def flush_advance(*_args):
        flush_polls[0] += 1
        if flush_polls[0] == 2:
            log_file.write_bytes(f'I1212 00:00:01.100000 1 main.go:2] Resuming conversation {session}\\n'.encode())
        return False

    flush_actor.terminal = SimpleNamespace(
        recent=interactive.READY, pending=False, prompt_submit_at=None, has_error_card=False,
        prompt_write_diagnostic=None,
        projection=SimpleNamespace(_visible_rows=lambda: [], begin=lambda *_: None, prefix=lambda: ''),
        advance=flush_advance,
        send=lambda *_a, **_kw: None,
    )
    with patch.object(flush_actor, '_wait', return_value={'session': session, 'step': 4, 'text': 'ok', 'usage': {}}):
        res = flush_actor.ask('继续', time.monotonic() + 5, Event())
    assert res['text'] == 'ok' and flush_polls[0] == 2 and flush_actor.ready is True

    # 4. 负向：普通轮次仅停在空模型步（文件尾）或紧随非 EMPTY_MODEL_OUTPUT_ERROR 业务行时抛出 unverified_empty_output；
    #    紧随其它 ERROR_MESSAGE（或非紧邻/非 SYSTEM）时抛出 agy_tui_native_error。
    for bad_seq, expected_err, expected_diag in (
        ((empty_planner,), 'agy_tui_unverified_answer', 'unverified_empty_output'),
        ((empty_planner, {**retry_text, 'step_index': 3}), 'agy_tui_unverified_answer', 'unverified_empty_output'),
        ((empty_planner, {**empty_error, 'error': 'other-failure'}), 'agy_tui_native_error', None),
        ((empty_planner, {**empty_error, 'step_index': 4}), 'agy_tui_native_error', None),
        ((empty_planner, {**empty_error, 'source': 'MODEL'}), 'agy_tui_native_error', None),
    ):
        try:
            read(*bad_seq)
        except InputError as error:
            assert str(error) == expected_err, (bad_seq, str(error), expected_err)
            assert error.diagnostic_code == expected_diag, (bad_seq, error.diagnostic_code, expected_diag)
        else:
            raise AssertionError(f'非法空输出序列未被拦截：{bad_seq}')

    # 首个模型步之前和空模型步之后的致命转录错误只用于终态，真实 CLI 记录优先。
    output_error = b'E1212 00:00:01.000000 1 errorreport.go:1] agent executor error: generating and executing: model output error: '
    terminal_error = b'E1212 00:00:02.000000 1 main.go:2] original CLI failure'
    for rows, logs, expected in (
        ((), [], 'transcript ERROR_MESSAGE: 原厂失败'),
        ((empty_planner,), [], 'transcript ERROR_MESSAGE: 原厂失败'),
        ((), [output_error + b'first', output_error + b'last'], (output_error + b'last').decode()),
        ((), [terminal_error, output_error + b'last'], terminal_error.decode()),
    ):
        attempt = interactive.AttemptDiagnostics()
        write_rows(*rows, {**empty_error, 'step_index': 2 + len(rows), 'error': ' 原厂失败 '})
        try:
            interactive._answer(home, session, 0, prompt, model, diagnostic=attempt)
        except InputError as error:
            assert str(error) == 'agy_tui_native_error'
            with patch.object(interactive, '_current_log_lines', return_value=logs):
                attempt.failure(error, object())
            assert attempt.facts['error_code'] == 'cli_execution_error'
            assert attempt.facts['cli_error_log'] == expected, attempt.facts
        else:
            raise AssertionError('原生错误未按原语义收口')
    assert interactive._executor_line(output_error + b'last') == ('ignored', {})

    # 5. Conversation._wait 有界宽限：宽限期内刷出 EMPTY_MODEL_OUTPUT_ERROR 与后续重试正文则恢复成功。
    def make_actor(advance_fn):
        actor = interactive.Conversation.__new__(interactive.Conversation)
        actor.home, actor.resume, actor.cursor = home, session, 0
        actor.prompt, actor.model, actor.worker_id = prompt, model, 'worker-1'
        actor.after_planner, actor.page_reader, actor.input_image_count = None, None, 0
        actor.caller = None
        actor.terminal = SimpleNamespace(pending=False, prompt_submit_at=None, has_error_card=False,
                                         advance=advance_fn)
        return actor

    polls = [0]
    def advance_recover(*_args):
        polls[0] += 1
        if polls[0] == 1:
            write_rows(empty_planner)
        elif polls[0] == 2:
            write_rows(empty_planner, empty_error)
        elif polls[0] == 3:
            write_rows(empty_planner, empty_error, retry_text)

    actor = make_actor(advance_recover)
    done = actor._wait(time.monotonic() + 5, None, None, None)
    assert done['text'] == '重试后的正文' and done['step'] == 4 and polls[0] == 3

    # 6. Conversation._wait 宽限超时：迟迟未刷出 EMPTY_MODEL_OUTPUT_ERROR 时，宽限截止后重抛 unverified_empty_output。
    write_rows(empty_planner)
    timeout_polls = [0]
    def advance_stall(*_args):
        timeout_polls[0] += 1
        time.sleep(0.02)

    actor2 = make_actor(advance_stall)
    with patch.object(interactive, 'EMPTY_OUTPUT_RETRY_GRACE_SECONDS', 0.05):
        started = time.monotonic()
        try:
            actor2._wait(time.monotonic() + 5, None, None, None)
        except InputError as error:
            assert str(error) == 'agy_tui_unverified_answer'
            assert error.diagnostic_code == 'unverified_empty_output'
        else:
            raise AssertionError('宽限超时后未重抛 unverified_empty_output')
        assert 0.04 <= time.monotonic() - started < 1.0 and timeout_polls[0] >= 2

    # 7. Conversation._wait 非空输出类 unverified 错误（如模型不符）不得进入宽限等待，应首轮立即抛出。
    write_rows({**retry_text, 'model': 'wrong-model'})
    fast_polls = [0]
    def advance_fast(*_args):
        fast_polls[0] += 1

    actor3 = make_actor(advance_fast)
    try:
        actor3._wait(time.monotonic() + 5, None, None, None)
    except InputError as error:
        assert str(error) == 'agy_tui_unverified_answer'
        assert error.diagnostic_code == 'unverified_planner_model'
    else:
        raise AssertionError('模型不符未立即抛出')
    assert fast_polls[0] == 1
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_internal_tool_arg_alignment_and_unverified_diagnostic_codes(self) -> None:
        """核对内置工具 1.5s 读库超时与 toolSummary/默认参数对齐，以及 7 项 unverified_* 诊断子码贯通。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, tui_caller_tools
from agy_runtime.contract import InputError

assert tui_caller_tools.INTERNAL_TOOL_DB_TIMEOUT == 1.5


def field(tag, value):
    size = len(value)
    length = bytearray()
    while size >= 128:
        length.append(size & 127 | 128)
        size >>= 7
    return tag + length + bytes([size]) + value


def raw_call(identity, name, arguments):
    return (field(b'\x0a', identity.encode()) + field(b'\x12', name.encode())
            + field(b'\x1a', json.dumps(arguments, ensure_ascii=False).encode()))


with TemporaryDirectory() as tmp:
    home = Path(tmp)
    session = str(uuid4())
    database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
    database.parent.mkdir(parents=True)

    def write_db(planned_call, executed_call=None):
        with closing(sqlite3.connect(database)) as db:
            db.executescript('DROP TABLE IF EXISTS steps; DROP TABLE IF EXISTS trajectory_meta; '
                             'CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, '
                             'step_format INTEGER, metadata BLOB, step_payload BLOB); '
                             'CREATE TABLE trajectory_meta (cascade_id TEXT);')
            db.execute('INSERT INTO trajectory_meta VALUES (?)', (session,))
            db.execute('INSERT INTO steps VALUES (2, 15, 3, 0, NULL, ?)',
                       (field(b'\xa2\x01', field(b'\x3a', planned_call)),))
            if executed_call is not None:
                db.execute('INSERT INTO steps VALUES (3, 132, 3, 0, ?, NULL)', (field(b'\x22', executed_call),))
            db.commit()

    # 1. 内置工具参数对齐正向：剥离 toolSummary 并允许单侧补齐默认字段。
    write_db(
        raw_call('int-1', 'manage_task', {'status': 'done'}),
        raw_call('int-1', 'manage_task', {'status': 'done', 'mode': 'default', 'toolSummary': '执行摘要'}),
    )
    assert tui_caller_tools.internal_tools_completed(
        home, session, 2, 4, [{'name': 'manage_task', 'args': {'status': 'done', 'toolSummary': '转录摘要'}}]
    ) is True

    # 2. 内置工具参数对齐负向：字段值冲突、互相缺失业务键、工具名不一致、调用 ID 不一致均严格拒绝。
    with patch.object(tui_caller_tools, 'INTERNAL_TOOL_DB_TIMEOUT', 0.02):
        # 字段值冲突
        write_db(
            raw_call('int-1', 'manage_task', {'status': 'done'}),
            raw_call('int-1', 'manage_task', {'status': 'failed'}),
        )
        assert tui_caller_tools.internal_tools_completed(
            home, session, 2, 4, [{'name': 'manage_task', 'args': {'status': 'done'}}]
        ) is False

        # 转录与执行互相缺失不同业务键
        write_db(
            raw_call('int-1', 'manage_task', {'status': 'done'}),
            raw_call('int-1', 'manage_task', {'status': 'done', 'extra_exec': 1}),
        )
        assert tui_caller_tools.internal_tools_completed(
            home, session, 2, 4, [{'name': 'manage_task', 'args': {'status': 'done', 'extra_transcript': 2}}]
        ) is False

        # 工具名不一致
        write_db(
            raw_call('int-1', 'manage_task', {'status': 'done'}),
            raw_call('int-1', 'list_resources', {'status': 'done'}),
        )
        assert tui_caller_tools.internal_tools_completed(
            home, session, 2, 4, [{'name': 'manage_task', 'args': {'status': 'done'}}]
        ) is False

        # 调用 ID 不一致
        write_db(
            raw_call('int-1', 'manage_task', {'status': 'done'}),
            raw_call('int-other', 'manage_task', {'status': 'done'}),
        )
        assert tui_caller_tools.internal_tools_completed(
            home, session, 2, 4, [{'name': 'manage_task', 'args': {'status': 'done'}}]
        ) is False

    # 3. 核对全部 7 项 unverified_* 诊断子码及 AttemptDiagnostics.failure() 贯通。
    prompt, model = '核对诊断', 'gemini-4-neon'
    archive = home / interactive.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    archive.parent.mkdir(parents=True)
    user = {'step_index': 1, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
            'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n'}
    ok_planner = {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                  'model': model, 'content': '正常回复', 'input_tokens': 10, 'cache_read_tokens': 0, 'output_tokens': 2}

    def expect_unverified(rows, expected_code, *, image_count=None):
        archive.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        try:
            interactive._answer(home, session, 0, prompt, model, image_count=image_count, allow_empty_suggestion=False)
        except InputError as error:
            assert str(error) == 'agy_tui_unverified_answer', str(error)
            assert error.diagnostic_code == expected_code, (error.diagnostic_code, expected_code)
            diag = interactive.AttemptDiagnostics()
            diag.failure(error)
            assert diag.facts['error_code'] == expected_code, (diag.facts, expected_code)
        else:
            raise AssertionError(f'未触发预期异常：{expected_code}')

    # (1) unverified_user_media
    expect_unverified([user], 'unverified_user_media', image_count=1)
    # (2) unverified_duplicate_planner
    expect_unverified([user, ok_planner, {**ok_planner, 'step_index': 3}], 'unverified_duplicate_planner')
    # (3) unverified_planner_source
    expect_unverified([user, {**ok_planner, 'source': 'SYSTEM'}], 'unverified_planner_source')
    # (4) unverified_planner_model
    expect_unverified([user, {**ok_planner, 'model': 'other-model'}], 'unverified_planner_model')
    # (5) unverified_internal_tool
    write_db(raw_call('int-1', 'manage_task', {'status': 'done'}), executed_call=None)
    internal_planner = {**ok_planner, 'content': None, 'tool_calls': [{'name': 'manage_task', 'args': {'status': 'done'}}]}
    with patch.object(tui_caller_tools, 'INTERNAL_TOOL_DB_TIMEOUT', 0.02):
        expect_unverified([user, internal_planner, {**ok_planner, 'step_index': 4}], 'unverified_internal_tool')
    # (6) unverified_empty_output
    expect_unverified([user, {**ok_planner, 'content': ''}], 'unverified_empty_output')
    # (7) unverified_planner_shape (含 tool_calls 非 list 与 content 非 str 两种形态)
    expect_unverified([user, {**ok_planner, 'tool_calls': 'invalid'}], 'unverified_planner_shape')
    expect_unverified([user, {**ok_planner, 'content': 123}], 'unverified_planner_shape')

    # 无子码的裸 agy_tui_unverified_answer 仍回退至 cli_protocol_error。
    fallback = interactive.AttemptDiagnostics()
    fallback.failure(InputError('agy_tui_unverified_answer'))
    assert fallback.facts['error_code'] == 'cli_protocol_error'
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_shadow_fork_away_summary_and_fallbacks(self) -> None:
        """核对离席摘要沿用主路径和分叉路径、WAL 恢复与并发或漂移时的冷导入。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt, tui_supervisor
from agy_runtime.storage import private_dir
from runtime_files import atomic_json

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'


def create_native_db(db_path: Path, session_id: str, step: int, *, wal: bool = False):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    if wal:
        db.execute('PRAGMA journal_mode=WAL')
    db.executescript(
        'CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, '
        'step_format INTEGER, metadata BLOB, step_payload BLOB); '
        'CREATE TABLE trajectory_meta (cascade_id TEXT, trajectory_id TEXT);'
    )
    db.execute('INSERT INTO trajectory_meta VALUES (?, ?)', (session_id, str(uuid4())))
    db.execute('INSERT INTO steps VALUES (?, 15, 3, 0, NULL, NULL)', (step,))
    db.commit()
    return db


def make_submission(req_id: str, session_key: str, contents: list, tools: list, *,
                    model: str = 'gemini-3-flash', progress_prompt: str = 'off'):
    expires_at = int((time.time() + 600) * 1000)
    return {
        'schema_version': 1,
        'type': 'submit',
        'request_id': req_id,
        'api_token_id': 7,
        'account_id': 27,
        'environment_id': 'env-27',
        'environment_generation': 1,
        'credential_snapshot': {
            'account_id': 27,
            'credential_generation': 1,
            'access_token': 'at-shadow',
            'expires_at': expires_at,
            'email': 'acct27@example.invalid',
        },
        'model': model,
        'native_model': 'MODEL_GEMINI_3_FLASH',
        'deadline_unix_ms': int((time.time() + 60) * 1000),
        'capture_enabled': False,
        'client_session': session_key,
        'messages_history': True,
        'tui_projection': False,
        'system_prompt_policy': {
            'schema_version': 1,
            'enabled': False,
            'rule_version': 'new-api-homoglyph-v1',
            'progress_prompt': progress_prompt,
            'subagent_prompt': 'off',
        },
        'body': {
            'systemInstruction': {'parts': [{'text': '主会话固定系统词'}]},
            'contents': contents,
            **({'tools': [{'functionDeclarations': tools}]} if tools else {}),
        },
    }


def wait_finalized(events: list, req_id: str, timeout: float = 5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for item in events:
            if item['type'] == 'job_finalized' and item['request_id'] == req_id:
                return item
        time.sleep(0.01)
    raise AssertionError(f'等待 {req_id} job_finalized 超时: {events}')


with tempfile.TemporaryDirectory() as root_dir:
    root = Path(root_dir)
    owner = tui_supervisor.TuiSupervisor.__new__(tui_supervisor.TuiSupervisor)
    owner.config = {'account_id': 27, 'environment_id': 'env-27', 'environment_generation': 1,
                    'max_workers': 2, 'proxy_url': None}
    owner.root = private_dir(root / 'work')
    owner.sessions = private_dir(root / 'sessions')
    owner.catalog = None
    owner.condition = tui_supervisor.threading.Condition()
    owner.diagnostic_lock = tui_supervisor.threading.Lock()
    owner.jobs = {}
    owner.finished = tui_supervisor.deque(maxlen=64)
    owner.receipts = tui_supervisor.OrderedDict()
    owner.controls = {}
    owner.attached = set()
    owner.shadow_attached = {}
    owner.idle = tui_supervisor.OrderedDict()
    owner.running = 0
    owner.reaping = []
    owner.closed = False
    owner.revision = 'e' * 64
    owner.relay = None
    owner.refresh_snapshot = None
    owner.credential_generation = 0
    owner.credential_identity = None
    owner.pool = SimpleNamespace(acquire=lambda: os.dup(0))
    events = []
    owner.emit = lambda kind, req_id=None, **fields: events.append({'type': kind, 'request_id': req_id, **fields})

    calls_seen = []
    tools = [{'name': 'Bash', 'description': '执行命令', 'parameters': {'type': 'object'}}]

    class StubConversation:
        compact = ''
        def __init__(self, image, folder, snapshot, proxy, model, previous, **kwargs):
            self.folder = Path(folder)
            self.home = self.folder / 'home'
            self.previous = previous
            self.kwargs = kwargs
            self.closed = False
            self.inherit_mcp = previous.get('inherit_mcp') if previous else bool(kwargs.get('tools'))
            db_exists = False
            db_latest = None
            if previous and previous.get('session'):
                db_path = self.home / '.gemini/antigravity-cli/conversations' / (previous['session'] + '.db')
                db_exists = db_path.is_file()
                if db_exists:
                    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                        db_latest = db.execute(
                            'SELECT idx, step_type, status FROM steps WHERE EXISTS '
                            '(SELECT 1 FROM trajectory_meta WHERE cascade_id=?) ORDER BY idx DESC LIMIT 1',
                            (previous['session'],),
                        ).fetchone()
            calls_seen.append({
                'folder': self.folder,
                'previous': previous,
                'native_history': kwargs.get('native_history'),
                'system': kwargs.get('system'),
                'tools': kwargs.get('tools'),
                'db_exists': db_exists,
                'db_latest': db_latest,
            })

        def alive(self):
            return not self.closed

        def close(self):
            self.closed = True

        def ask(self, prompt, until, cancelled, *, before_write=None, **kwargs):
            if self.kwargs.get('native_history') and kwargs.get('diagnostic') is not None:
                kwargs['diagnostic'].observe('history_seed_ms')
            if before_write:
                before_write()
            session_id = self.previous['session'] if self.previous else str(uuid4())
            step = (self.previous['step'] + 2) if self.previous else 2
            if self.previous:
                # 模拟原厂在同一库追加新步骤，下一次影子读取应仍从主轮末步开始。
                db_path = self.home / '.gemini/antigravity-cli/conversations' / (session_id + '.db')
                with closing(sqlite3.connect(db_path)) as db, db:
                    db.execute('INSERT INTO steps VALUES (?, 15, 3, 0, NULL, NULL)', (step,))
            return {
                'session': session_id,
                'worker_id': 'shadow-worker-1',
                'step': step,
                'text': 'Goal: finish shadow fork. Next: run tests.',
                'usage': {'promptTokenCount': 120000, 'cachedContentTokenCount': 118000},
            }

    session_key = '9601afe343fd4e01a735c89b0d04ce2f' * 2
    scope = hashlib.sha256(json.dumps([27, 'env-27', 1, 7, session_key]).encode()).hexdigest()
    ws_id = uuid4().hex
    main_session = str(uuid4())
    main_folder = private_dir(owner.sessions / scope)
    main_root = private_dir(private_dir(main_folder / 'workspaces') / ws_id)
    main_db_path = main_root / 'home' / '.gemini/antigravity-cli/conversations' / (main_session + '.db')
    # 保留尚未合并的 WAL，验证备份覆盖已提交事务。
    wal_conn = create_native_db(main_db_path, main_session, 2, wal=True)
    try:
        turn1_user = {'role': 'user', 'parts': [{'text': '帮我优化 AGY 离席摘要的冷写问题'}]}
        turn1_model = {'role': 'model', 'parts': [{'text': '已完成方案 A 只读影子克隆的架构梳理，准备开始落地。'}]}
        public = tui_supervisor._save_visible_history(main_folder, None, [turn1_user], [turn1_user], turn1_model)

        # 用主会话的 progress_prompt='system' 计算固定系统词摘要。
        probe_value = {
            'has_system_policy': True,
            'system_prompt_policy': {
                'schema_version': 1, 'enabled': False, 'rule_version': 'new-api-homoglyph-v1',
                'progress_prompt': 'system', 'subagent_prompt': 'off',
            },
            'body': {'systemInstruction': {'parts': [{'text': '主会话固定系统词'}]}, 'contents': [turn1_user]},
        }
        owner._project_system(probe_value, 'system', 'off')
        pinned_system = probe_value['agent_system']
        pinned_sha = probe_value['agent_system_sha256']

        main_checkpoint = {
            'phase': 'ready',
            'model': 'gemini-3-flash',
            'kernel': tui_supervisor.BUILTIN,
            'workspace': ws_id,
            'session': main_session,
            'step': 2,
            'structured_history': True,
            'history_key': public['key'],
            'visible_history': public,
            'inherit_mcp': True,
            'agent_system_sha256': pinned_sha,
            'effective_progress_prompt': 'system',
            'effective_subagent_prompt': 'off',
            'reminder_sha256': None,
        }
        atomic_json(main_folder / 'session.json', main_checkpoint)
        main_state_before = (main_folder / 'session.json').read_bytes()

        # 借用相同 HOME 前须先关闭旧进程。
        idle_sentinel = SimpleNamespace(closed=False, alive=lambda: True, close=lambda: setattr(idle_sentinel, 'closed', True))
        owner.idle[scope] = tui_supervisor.IdleConversation(
            idle_sentinel, owner.revision, 1, int((time.time() + 600) * 1000), time.monotonic(), None
        )
        # 另有空闲名额可回收时，摘要不应挤掉借用快照的主会话。单名额时仍可正常腾位。
        owner.shadow_attached[scope] = None
        owner.idle['other'] = object()
        assert owner._pop_eviction_victim()[0] == 'other'
        victim, saved = owner._pop_eviction_victim()
        assert victim == scope and saved.actor is idle_sentinel
        owner.idle[scope] = saved
        owner.shadow_attached.pop(scope)

        away_turn = {'role': 'user', 'parts': [{'text': tui_supervisor.AWAY_SUMMARY_PROMPT}]}

        with patch.object(interactive, 'Conversation', StubConversation):
            # 1. Exact 匹配正向（含 WAL 活跃库 + 固定系统词继承 + 主会话零污染）。
            req1 = str(UUID(int=901))
            owner.submit(make_submission(req1, session_key, [turn1_user, turn1_model, away_turn], tools))
            fin1 = wait_finalized(events, req1)
            assert fin1['status'] == 'completed', fin1
            assert fin1['tui_diagnostic']['shadow_fork'] == 'exact', fin1
            assert isinstance(fin1['tui_diagnostic'].get('shadow_clone_ms'), int), fin1
            assert len(calls_seen) == 1
            c1 = calls_seen[-1]
            expected_shadow = main_folder / 'shadow'
            assert c1['folder'] == main_root, c1['folder']
            assert c1['previous'] == {'phase': 'ready', 'session': main_session, 'step': 2,
                                      'inherit_mcp': True, 'workspace': ws_id}, c1['previous']
            assert c1['native_history'] is None
            assert c1['system'] == pinned_system
            assert c1['db_exists'] is True and c1['db_latest'] == (2, 15, 3)
            # 主会话状态保持，退役的旧进程不再持有凭据。
            assert list(expected_shadow.iterdir()) == []
            assert not owner.shadow_attached
            assert (main_folder / 'session.json').read_bytes() == main_state_before
            assert scope not in owner.idle and idle_sentinel.closed
            wal_conn.close()

            # 2. 第二次离席摘要沿用主会话的工作区和已回滚的末步。
            req2 = str(UUID(int=902))
            def shadow_input(request, contents):
                data = make_submission(request, session_key, contents, tools)
                data['shadow_session'] = data.pop('client_session')
                return data

            owner.submit(shadow_input(req2, [turn1_user, turn1_model, away_turn]))
            fin2 = wait_finalized(events, req2)
            assert fin2['status'] == 'completed' and fin2['tui_diagnostic']['shadow_fork'] == 'exact'
            assert calls_seen[-1]['folder'] == main_root and calls_seen[-1]['db_latest'] == (2, 15, 3)
            assert list(expected_shadow.iterdir()) == []

            # 3. 长会话尾轮切片（tail 匹配，含 thought 剥离）+ history-workspaces 分叉路由穿透。
            forked_scope = tui_supervisor._digest([scope, 'forked-903'])
            forked_folder = private_dir(owner.sessions / forked_scope)
            forked_session = str(uuid4())
            forked_ws = uuid4().hex
            forked_root = private_dir(private_dir(forked_folder / 'workspaces') / forked_ws)
            forked_db = forked_root / 'home' / '.gemini/antigravity-cli/conversations' / (forked_session + '.db')
            create_native_db(forked_db, forked_session, 6).close()
            turn2_user = {'role': 'user', 'parts': [{'text': '继续验证分叉会话上的离席摘要切片匹配'}]}
            turn2_model = {'role': 'model', 'parts': [{'text': '已确认分叉工作区与尾轮切片匹配规则，进入回归验证阶段。'}]}
            forked_public = tui_supervisor._save_visible_history(
                forked_folder, None, [turn1_user, turn1_model, turn2_user], [turn1_user, turn1_model, turn2_user], turn2_model
            )
            atomic_json(forked_folder / 'session.json', {
                **main_checkpoint, 'workspace': forked_ws, 'session': forked_session, 'step': 6,
                'history_key': forked_public['key'], 'visible_history': forked_public,
            })
            routes = private_dir(main_folder / 'history-workspaces')
            atomic_json(routes / (forked_public['key'] + '.json'), {'scope': forked_scope})
            # 模拟 Claude Code 丢弃最旧轮次且在末条回复附带 thought 块。
            sliced_history = [
                {'role': 'user', 'parts': [{'text': '被微压缩改写过的更早一轮工具结果'}]},
                {'role': 'model', 'parts': [{'text': '内部思考片段', 'thought': True}, *turn2_model['parts']]},
            ]
            req3 = str(UUID(int=903))
            owner.submit(shadow_input(req3, [*sliced_history, away_turn]))
            fin3 = wait_finalized(events, req3)
            assert fin3['status'] == 'completed', fin3
            assert fin3['tui_diagnostic']['shadow_fork'] == 'tail', fin3
            c3 = calls_seen[-1]
            assert c3['folder'] == forked_root
            assert c3['previous']['session'] == forked_session and c3['previous']['step'] == 6
            assert c3['native_history'] is None
            assert list((forked_folder / 'shadow').iterdir()) == []

            # 4. 主会话繁忙（in owner.attached）与并发影子占位（in owner.shadow_attached）：均无感回退冷灌，不报 busy。
            owner.attached.add(scope)
            try:
                req4 = str(UUID(int=904))
                owner.submit(shadow_input(req4, [turn1_user, turn1_model, away_turn]))
                fin4 = wait_finalized(events, req4)
                assert fin4['status'] == 'completed', fin4
                assert 'shadow_fork' not in fin4.get('tui_diagnostic', {})
                assert calls_seen[-1]['previous'] is None and calls_seen[-1]['native_history'] is not None
            finally:
                owner.attached.discard(scope)

            owner.shadow_attached[scope] = None
            try:
                req5 = str(UUID(int=905))
                owner.submit(shadow_input(req5, [turn1_user, turn1_model, away_turn]))
                fin5 = wait_finalized(events, req5)
                assert fin5['status'] == 'completed', fin5
                assert 'shadow_fork' not in fin5.get('tui_diagnostic', {})
                assert calls_seen[-1]['previous'] is None and calls_seen[-1]['native_history'] is not None
            finally:
                owner.shadow_attached.pop(scope)

            # 同时携带写键与辅助键必须拒绝。两端识别差异也不能污染主会话。
            malformed = shadow_input(str(UUID(int=907)), [turn1_user, turn1_model, away_turn])
            malformed['client_session'] = session_key
            try:
                owner.submit(malformed)
            except tui_supervisor.InputError as error:
                assert str(error) == 'agy_tui_session_invalid'
            else:
                raise AssertionError('双重会话身份误获授权')
            req8 = str(UUID(int=908))
            owner.submit(shadow_input(req8, [turn1_user, turn1_model, {'role':'user', 'parts':[{'text':'普通追问'}]}]))
            assert wait_finalized(events, req8)['status'] == 'completed'
            assert calls_seen[-1]['previous'] is None
            assert (main_folder / 'session.json').read_bytes() == main_state_before
            assert scope not in owner.idle

            # 5. 备份期间主库发生并发写入（末步漂移至 step=4）：安全回退冷灌并记录 shadow_fork_fallback='db_changed'。
            with closing(sqlite3.connect(main_db_path)) as db, db:
                db.execute('INSERT INTO steps VALUES (4, 15, 3, 0, NULL, NULL)')
            req6 = str(UUID(int=906))
            owner.submit(shadow_input(req6, [turn1_user, turn1_model, away_turn]))
            fin6 = wait_finalized(events, req6)
            assert fin6['status'] == 'completed', fin6
            assert fin6['tui_diagnostic'].get('shadow_fork_fallback') == 'db_changed', fin6
            assert 'shadow_fork' not in fin6['tui_diagnostic']
            assert fin6['tui_diagnostic']['history_seed_reason'] == 'auxiliary'
            c6 = calls_seen[-1]
            assert c6['previous'] is None and c6['native_history'] is not None
            assert c6['folder'] != main_root
            assert list(expected_shadow.iterdir()) == []
            assert not owner.shadow_attached
    finally:
        wal_conn.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_gemini_history_fork_reuses_forked_workspace_on_followup(self) -> None:
        """核对 Gemini 协议（messages_history=False）含历史工具轮在 history_fork 后，后续轮次通过 history-workspaces 命中分叉工作区并复用热进程。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = r"""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt, tui_supervisor
from agy_runtime.storage import private_dir

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'


def make_submission(req_id: str, session_key: str, contents: list, tools: list, *, history_fork: bool = False):
    expires_at = int((time.time() + 600) * 1000)
    return {
        'schema_version': 1,
        'type': 'submit',
        'request_id': req_id,
        'api_token_id': 7,
        'account_id': 14,
        'environment_id': 'env-14',
        'environment_generation': 1,
        'credential_snapshot': {
            'account_id': 14,
            'credential_generation': 1,
            'access_token': 'at-gemini-fork',
            'expires_at': expires_at,
            'email': 'acct14@example.invalid',
        },
        'model': 'gemini-3-flash',
        'native_model': 'MODEL_GEMINI_3_FLASH',
        'deadline_unix_ms': int((time.time() + 60) * 1000),
        'capture_enabled': False,
        'client_session': session_key,
        'messages_history': False,
        'tui_projection': False,
        'tui_history_fork': history_fork,
        'body': {
            'contents': contents,
            **({'tools': [{'functionDeclarations': tools}]} if tools else {}),
        },
    }


def wait_terminal(events: list, req_id: str, timeout: float = 5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for item in events:
            if item.get('request_id') == req_id and item.get('type') in ('job_finalized', 'rejected'):
                return item
        time.sleep(0.01)
    raise AssertionError(f'等待 {req_id} 终态超时: {events}')


with tempfile.TemporaryDirectory() as root_dir:
    root = Path(root_dir)
    owner = tui_supervisor.TuiSupervisor.__new__(tui_supervisor.TuiSupervisor)
    owner.config = {'account_id': 14, 'environment_id': 'env-14', 'environment_generation': 1,
                    'max_workers': 2, 'proxy_url': None}
    owner.root = private_dir(root / 'work')
    owner.sessions = private_dir(root / 'sessions')
    owner.catalog = None
    owner.condition = tui_supervisor.threading.Condition()
    owner.diagnostic_lock = tui_supervisor.threading.Lock()
    owner.jobs = {}
    owner.finished = tui_supervisor.deque(maxlen=64)
    owner.receipts = tui_supervisor.OrderedDict()
    owner.controls = {}
    owner.attached = set()
    owner.shadow_attached = {}
    owner.idle = tui_supervisor.OrderedDict()
    owner.running = 0
    owner.reaping = []
    owner.closed = False
    owner.revision = 'e' * 64
    owner.relay = None
    owner.refresh_snapshot = None
    owner.credential_generation = 0
    owner.credential_identity = None
    owner.pool = SimpleNamespace(acquire=lambda: os.dup(0))
    events = []
    owner.emit = lambda kind, req_id=None, **fields: events.append({'type': kind, 'request_id': req_id, **fields})

    actors = []
    ask_log = []
    tools = [{'name': 'Read', 'description': '读文件', 'parameters': {'type': 'object'}}]

    class StubConversation:
        compact = ''
        def __init__(self, image, folder, snapshot, proxy, model, previous, **kwargs):
            self.folder = Path(folder)
            self.home = self.folder / 'home'
            self.previous = previous
            self.tools = kwargs.get('tools') or []
            self.kwargs = kwargs
            self.closed = False
            self.session_id = previous['session'] if previous else str(uuid4())
            self.step = previous['step'] if previous else 0
            self.inherit_mcp = bool(self.tools)
            self.caller = SimpleNamespace() if self.tools else None
            actors.append(self)

        def alive(self):
            return not self.closed

        def close(self):
            self.closed = True

        def ask(self, prompt, until, cancelled, *, before_write=None, **kwargs):
            if before_write:
                before_write()
            self.step += 2
            ask_log.append((self, prompt))
            return {
                'session': self.session_id,
                'worker_id': 'worker-1',
                'step': self.step,
                'text': f'回复:{prompt}',
                'usage': {'promptTokenCount': 50000, 'cachedContentTokenCount': 48000},
            }

    session_key = 'f9fd18fa37374ec6b5b9c15fa08a9aae' * 2
    scope = hashlib.sha256(json.dumps([14, 'env-14', 1, 7, session_key]).encode()).hexdigest()

    hist_prefix = [
        {'role': 'user', 'parts': [{'text': '帮我查一下日志'}]},
        {'role': 'model', 'parts': [{'functionCall': {'id': 'c1', 'name': 'Read', 'args': {'path': 'a.log'}}}]},
        {'role': 'user', 'parts': [{'functionResponse': {'id': 'c1', 'name': 'Read', 'response': {'ok': True}}}]},
        {'role': 'model', 'parts': [{'text': '日志正常'}]},
    ]
    turn1 = [*hist_prefix, {'role': 'user', 'parts': [{'text': '第一轮追问'}]}]
    with patch.object(interactive, 'Conversation', StubConversation):
        # 1. 首轮冷导入含历史工具调用的 Gemini 对话，在主作用域 scope 落盘就绪检查点。
        req1 = str(UUID(int=1001))
        owner.submit(make_submission(req1, session_key, turn1, tools))
        fin1 = wait_terminal(events, req1)
        assert fin1['type'] == 'job_finalized' and fin1['status'] == 'completed', fin1
        main_state_path = owner.sessions / scope / 'session.json'
        main_state_before = main_state_path.read_bytes()

        # 2. 客户端裁剪/改写了早先历史后发起新文本轮：主工作区拒绝为 agy_tui_history_mismatch。
        trimmed_turn2 = [
            {'role': 'user', 'parts': [{'text': '裁剪后的摘要前文'}]},
            {'role': 'model', 'parts': [{'functionCall': {'id': 'c1', 'name': 'Read', 'args': {'path': 'a.log'}}}]},
            {'role': 'user', 'parts': [{'functionResponse': {'id': 'c1', 'name': 'Read', 'response': {'ok': True}}}]},
            {'role': 'model', 'parts': [{'text': '日志正常'}]},
            {'role': 'user', 'parts': [{'text': '继续'}]},
        ]
        req2_rej = str(UUID(int=1002))
        owner.submit(make_submission(req2_rej, session_key, trimmed_turn2, tools, history_fork=False))
        rej2 = wait_terminal(events, req2_rej)
        assert rej2['type'] == 'rejected' and rej2['code'] == 'agy_tui_history_mismatch', rej2

        # 3. 网关带 tui_history_fork=True 重发：创建分叉工作区 W1，写入 history-workspaces 路由并置 history_prompt_key=True。
        req2_fork = str(UUID(int=1003))
        owner.submit(make_submission(req2_fork, session_key, trimmed_turn2, tools, history_fork=True))
        fin2 = wait_terminal(events, req2_fork)
        assert fin2['type'] == 'job_finalized' and fin2['status'] == 'completed', fin2
        branch_actor = actors[-1]
        assert branch_actor.folder.parent.parent.name != scope
        branch_scope = branch_actor.folder.parent.parent.name
        branch_state = json.loads((owner.sessions / branch_scope / 'session.json').read_text(encoding='utf-8'))
        assert branch_state.get('history_prompt_key') is True
        assert main_state_path.read_bytes() == main_state_before

        # 4. 下一轮（messages_history=False, history_fork=False）携同字面“继续”续问：
        #    直接经 history-workspaces 路由命中 W1 并复用原热进程（不新建 Conversation，无二次冷灌）。
        turn3 = [*trimmed_turn2, {'role': 'model', 'parts': [{'text': '回复:继续'}]}, {'role': 'user', 'parts': [{'text': '继续'}]}]
        actors_before_turn3 = len(actors)
        req3 = str(UUID(int=1004))
        owner.submit(make_submission(req3, session_key, turn3, tools, history_fork=False))
        fin3 = wait_terminal(events, req3)
        assert fin3['type'] == 'job_finalized' and fin3['status'] == 'completed', fin3
        assert len(actors) == actors_before_turn3, f'期望复用分叉热进程，实际新建了进程: {len(actors)}'
        assert ask_log[-1][0] is branch_actor
        branch_state_after = json.loads((owner.sessions / branch_scope / 'session.json').read_text(encoding='utf-8'))
        assert branch_state_after.get('history_prompt_key') is True
        assert main_state_path.read_bytes() == main_state_before
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_tui_headless_search_extracts_summary_from_search_web_trajectory(self) -> None:
        """V2 独立搜索从 SearchWeb protobuf 提取来源与摘要正文，缺省或空白摘要按旧形态省略。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        orchestrator = artifact.REPO / 'services/orchestrator'
        program = """
import io, json, sqlite3, sys, tempfile, threading, time, uuid
from pathlib import Path

sys.path.insert(0, sys.argv[2])
sys.path.insert(0, sys.argv[1])
from agy_runtime import headless_search

def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7f
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)

def field(num, data):
    raw = data.encode() if isinstance(data, str) else data
    return varint((num << 3) | 2) + varint(len(raw)) + raw

def make_db(home, conversation, query, sources, summary=None):
    db_path = home / '.gemini/antigravity-cli/conversations' / (conversation + '.db')
    db_path.parent.mkdir(parents=True, exist_ok=True)
    search_pb = field(1, query)
    for url, title in sources:
        doc = field(1, url) + (field(4, title) if title else b'')
        search_pb += field(3, doc)
    if summary is not None:
        search_pb += field(4, summary)
    any_pb = field(1, 'type.googleapis.com/exa.cortex.core.tools.SearchWeb') + field(2, search_pb)
    step_pb = field(140, field(2, field(6, any_pb)))
    db = sqlite3.connect(db_path)
    try:
        db.execute('CREATE TABLE trajectory_meta (cascade_id TEXT)')
        db.execute('CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, step_format INTEGER, step_payload BLOB)')
        db.execute('INSERT INTO trajectory_meta VALUES (?)', (conversation,))
        db.execute('INSERT INTO steps VALUES (1, 132, 3, 0, ?)', (step_pb,))
        db.commit()
    finally:
        db.close()

class FakeProcess:
    def __init__(self, events):
        raw = ''.join(json.dumps(e, ensure_ascii=False) + '\\n' for e in events).encode()
        self.stdout = io.BytesIO(raw)
    def wait(self, timeout=None):
        return 0

with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    conv1 = str(uuid.uuid4())
    query = 'cindy github'
    url = 'https://vertexaisearch.cloud.google.com/grounding-api-redirect/fixture'
    make_db(home, conv1, query, [(url, 'github.com')], summary='makecindy/cindy 摘要正文[1]')
    sources, summary = headless_search._sources(home, conv1, 1, query)
    assert sources == [{'url': url, 'title': 'github.com'}], sources
    assert summary == 'makecindy/cindy 摘要正文[1]', summary

    events = [
        {'event': 'step_update', 'step_update': {
            'step_type': 'tool', 'tool_name': 'search_web', 'state': 'DONE',
            'conversation_id': conv1, 'step_index': 1, 'tool_info': {'parameters': {'query': query}},
        }},
        {'event': 'result', 'result': {
            'status': 'SUCCESS', 'conversation_id': conv1,
            'usage': {'input_tokens': 20, 'output_tokens': 5, 'thinking_tokens': 2, 'cache_read_tokens': 4},
        }},
    ]
    orig_events = headless_search._events
    try:
        headless_search._events = lambda proc, until, cancelled: iter(events)
        receipt = headless_search._receipt(FakeProcess(events), home, query, time.monotonic() + 10, threading.Event())
        assert receipt['sources'] == [{'url': url, 'title': 'github.com'}], receipt
        assert receipt['summary'] == 'makecindy/cindy 摘要正文[1]', receipt
        assert receipt['usage'] == {'input_tokens': 16, 'cache_read_input_tokens': 4, 'output_tokens': 7}, receipt

        # 无 summary 字段或仅空白时不附带 summary 键
        for blank in (None, '   \\n '):
            conv_blank = str(uuid.uuid4())
            make_db(home, conv_blank, query, [(url, 'github.com')], summary=blank)
            blank_events = [
                {'event': 'step_update', 'step_update': {
                    'step_type': 'tool', 'tool_name': 'search_web', 'state': 'DONE',
                    'conversation_id': conv_blank, 'step_index': 1, 'tool_info': {'parameters': {'query': query}},
                }},
                {'event': 'result', 'result': {
                    'status': 'SUCCESS', 'conversation_id': conv_blank,
                    'usage': {'input_tokens': 10, 'output_tokens': 3, 'thinking_tokens': 0, 'cache_read_tokens': 0},
                }},
            ]
            headless_search._events = lambda proc, until, cancelled, ev=blank_events: iter(ev)
            blank_receipt = headless_search._receipt(FakeProcess(blank_events), home, query, time.monotonic() + 10, threading.Event())
            assert 'summary' not in blank_receipt, blank_receipt

        # 异常 UTF-8 字节的 summary 容错解码，绝不阻断正常搜索。
        conv_bad = str(uuid.uuid4())
        make_db(home, conv_bad, query, [(url, 'github.com')], summary=b'ok-' + bytes([255]) + b'-tail')
        bad_sources, bad_summary = headless_search._sources(home, conv_bad, 1, query)
        assert bad_sources == [{'url': url, 'title': 'github.com'}] and 'ok-' in bad_summary and 'tail' in bad_summary
    finally:
        headless_search._events = orig_events
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate), str(orchestrator)],
                       check=True)

    def test_registration_rebuild_matches_frozen_release(self) -> None:
        """禁用站点依赖后实际登记唯一现役 1.6.1 V2 候选，核对归档、收据与 adapter.json 摘要保护。@return 无。"""
        with tempfile.TemporaryDirectory() as temporary:
            subprocess.run([sys.executable, '-B', '-E', '-S', artifact.__file__,
                'prepare-registration', '--directory', temporary], check=True, stdout=subprocess.DEVNULL)
            target = Path(temporary) / artifact.REGISTRATION_ARCHIVE
            self.assertEqual(artifact.REGISTRATION_BYTES, target.stat().st_size)
            self.assertEqual(artifact.REGISTRATION_SHA256, hashlib.sha256(target.read_bytes()).hexdigest())
            with tarfile.open(target, 'r:gz') as archive:
                files = {item.name for item in archive.getmembers() if item.isfile()}
                receipts = {}
                for kernel_id in artifact.REGISTRATION_KERNELS:
                    with archive.extractfile(f'{kernel_id}/kernel.json') as stream:
                        receipts[kernel_id] = json.loads(stream.read())
            self.assertEqual(47, len(files))
            self.assertEqual(1, len(artifact.REGISTRATION_KERNELS))
            v161, = artifact.REGISTRATION_KERNELS
            self.assertEqual('1.6.1', receipts[v161]['source_version'])
            self.assertEqual(artifact.CANDIDATE_161_SHA256, receipts[v161]['source_sha256'])
            self.assertIn(f'{v161}/agy_runtime/token_relay.py', files)
            self.assertIn(f'{v161}/agy_runtime/subagent_prompt.py', files)
            self.assertIn(f'{v161}/agy_runtime/tui_native_history.py', files)
            self.assertIn(f'{v161}/agy_runtime/tui_stream.py', files)
            self.assertIn(f'{v161}/agy_runtime/auto_compact.py', files)
            self.assertIn(f'{v161}/agy_runtime/pdf_render.py', files)
            self.assertIn(f'{v161}/agy_runtime/unicode17.py', files)
            self.assertIn(f'{v161}/agy_runtime/adapter.json', files)
            self.assertEqual({f'{v161}/kernel.json'},
                {name for name in files if name.endswith('/kernel.json')})
            with tarfile.open(target, 'r:gz') as archive:
                archive.extractall(temporary, filter='data')
            orchestrator = str(artifact.REPO / 'services/orchestrator')
            check_budget = (
                'import sys; sys.path[:0] = sys.argv[1:]; '
                'from agy_runtime.tui_caller_tools import eager_token_budget; '
                'assert eager_token_budget() == 19000'
            )
            subprocess.run([sys.executable, '-B', '-E', '-S', '-c', check_budget,
                            str(Path(temporary) / v161), orchestrator], check=True)

    def test_registration_digest_failure_preserves_prior_output(self) -> None:
        """归档摘要不符时保全已存在的输出。@return 无。"""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            output = directory / artifact.REGISTRATION_ARCHIVE
            output.write_bytes(b'prior-registration')
            with patch.object(artifact, 'REGISTRATION_SHA256', '0' * 64):
                with self.assertRaisesRegex(ValueError, '登记归档摘要不符'):
                    artifact.prepare_registration(artifact.REPO, directory)
            self.assertEqual(b'prior-registration', output.read_bytes())
            self.assertEqual([output], list(directory.iterdir()))

    def test_tui_toolsearch_zero_cache_loss_hot_add_expansion_and_stdio_isolation(self) -> None:
        """核对 DeferredToolPlaceholder 强制 Lazy、冻结 tools/list + extra_definitions.json 热增、
        listed() 不等待扩展工具、tool_reference 展开与超 10KB steer、以及 _split_frozen_tools 与 2.1.354 辅助模板。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
from subprocess import PIPE, Popen
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive as tui, tui_supervisor as sup
from agy_runtime.contract import InputError
from agy_runtime.tui_caller_tools import (
    ALWAYS_LAZY_TOOLS, CORE_EAGER_TOOLS, CallerTools,
    expand_response_tool_references, expand_tool_references,
    has_lazy_tools, monotonic_tool_delta, plan_steer,
)

def decl(name, desc='工具描述', props=None):
    return {'name': name, 'description': desc, 'inputSchema': {'type': 'object', 'properties': props or {}}}

# 1. DeferredToolPlaceholder 强制归入 Lazy（即使整体体积远小于预算），且 2.1.354 内置工具纳入 CORE_EAGER_TOOLS。
for tool_name in ('CronCreate', 'CronDelete', 'CronList', 'ScheduleWakeup', 'StructuredOutput'):
    assert tool_name in CORE_EAGER_TOOLS
assert 'DeferredToolPlaceholder' in ALWAYS_LAZY_TOOLS

turn0 = [decl('Read'), decl('ToolSearch'), decl('DeferredToolPlaceholder', '占位' * 2000)]
assert has_lazy_tools(turn0) is True
assert has_lazy_tools([decl('Read'), decl('Edit')]) is False

# 2. monotonic_tool_delta：允许单调增量与重排，严格拦截删工具、改 Schema、重名与空旧集扩容。
web_search = decl('WebSearch', '联网搜索', {'query': {'type': 'string'}})
long_mcp = decl('mcp__playwright_server__' + 'x' * 50, '长名外部工具', {'url': {'type': 'string'}})
summary_tool = decl('CustomWithSummary', '带摘要参数', {'toolSummary': {'type': 'string'}, 'path': {'type': 'string'}})
turn1 = [*turn0, web_search, long_mcp, summary_tool]

assert monotonic_tool_delta(turn0, list(reversed(turn0))) == []
assert monotonic_tool_delta(turn0, turn1) == [web_search, long_mcp, summary_tool]
assert monotonic_tool_delta(turn1, turn0) is None
assert monotonic_tool_delta(turn0, [decl('Read', '改了描述'), turn0[1], turn0[2]]) is None
assert monotonic_tool_delta([], turn0) is None
assert monotonic_tool_delta(turn0, [*turn0, web_search, web_search]) is None

# 3. CallerTools 冻结首轮 definitions.json / listed_names，configure/listed 绝不等待 extra_tools；
#    热增工具通过 extra_definitions.json 对 stdio 的 tools/call 与 resources/read 立即可用，未知工具一律 -32601。
with TemporaryDirectory() as tmp, patch.object(tui, 'publish_access_document'):
    root = Path(tmp)
    with closing(CallerTools(root, turn0)) as caller:
        assert caller.eager == {'Read', 'ToolSearch'}
        assert caller.lazy == {'DeferredToolPlaceholder'}
        assert caller.listed_names == {'Read', 'ToolSearch', 'DeferredToolPlaceholder'}
        assert caller.can_add_tools is True

        home, _ = tui._paths(root, {}, caller, system='')
        server_cfg = json.loads((home / '.gemini/config/mcp_config.json').read_bytes())['mcpServers']['flowercaller']
        assert server_cfg['tools'] == {
            'Read': {'eager': True},
            'ToolSearch': {'eager': True},
            'DeferredToolPlaceholder': {'eager': False},
        }
        settings = json.loads((home / tui.TRANSCRIPT.parent / 'settings.json').read_bytes())
        assert settings['permissions']['allow'] == ['mcp(flowercaller/*)']
        assert 'command(*)' in settings['permissions']['deny']

        # 模拟原厂完成首轮 tools/list 缓存落盘（绝无扩展工具文件）。
        cache_dir = home / '.gemini/antigravity-cli/mcp/flowercaller'
        cache_dir.mkdir(parents=True, exist_ok=True)
        for name in caller.listed_names:
            (cache_dir / f'{name}.json').write_text('{}')
        (caller.folder / 'listed').write_text('true')
        assert caller.listed(home) is True

        # 启动真实 stdio 子进程：先拉取 Turn 0 tools/list，再热增 3 个新工具。
        proc = Popen([server_cfg['command'], *server_cfg['args']], stdin=PIPE, stdout=PIPE, text=True)
        try:
            def rpc(req_id, method, params=None):
                proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params or {}}) + '\n')
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            assert rpc(1, 'initialize', {'protocolVersion': '2024-11-05'})['result']['serverInfo']['name'] == 'flowercaller'
            first_list = rpc(2, 'tools/list')['result']['tools']
            assert [t['name'] for t in first_list] == ['Read', 'ToolSearch', 'DeferredToolPlaceholder']
            # 未热增前读取 WebSearch 或未知工具均被严格拒绝 (-32601)。
            assert rpc(3, 'resources/read', {'uri': 'schema://WebSearch'})['error']['code'] == -32601
            assert rpc(4, 'tools/call', {'name': 'EvilTool', 'arguments': {}})['error']['code'] == -32601

            # 热增 3 个新工具：definitions.json 与 tools/list 永久冻结不变，listed() 仍为 True。
            added = caller.add_tools([web_search, long_mcp, summary_tool])
            assert len(added) == 3
            assert caller.listed(home) is True
            second_list = rpc(5, 'tools/list')['result']['tools']
            assert second_list == first_list

            # resources/read 立即读出新热增工具（含长名别名与 toolSummary 包装 Schema）。
            long_wire = next(w for w, (orig, _) in caller.names.items() if orig == long_mcp['name'])
            assert long_wire.startswith('fn_')
            assert caller.names['CustomWithSummary'] == ('CustomWithSummary', True)
            ws_schema = json.loads(''.join(c['text'] for c in rpc(6, 'resources/read', {'uri': 'schema://WebSearch'})['result']['contents']))
            assert ws_schema['name'] == 'WebSearch'
            long_schema = json.loads(''.join(c['text'] for c in rpc(7, 'resources/read', {'uri': 'schema://' + long_wire})['result']['contents']))
            assert long_mcp['name'] in long_schema['description']
            # 未登记工具仍返回 -32601。
            assert rpc(8, 'tools/call', {'name': 'StillUnknown', 'arguments': {}})['error']['code'] == -32601
            # 真实 tools/call 往返核对热增工具（WebSearch）经 extra_definitions.json 派发并收到回包。
            import threading, time
            reply_seen = []
            def reply_once():
                from agy_runtime.tui_caller_stdio import publish as _pub
                for _ in range(500):
                    calls = list(caller.folder.glob('call-*'))
                    if calls:
                        key = calls[0].name.removeprefix('call-')
                        reply_seen.append(json.loads(calls[0].read_bytes()))
                        _pub(caller.folder / ('reply-' + key), {'content': [{'type': 'text', 'text': 'hot-call-ok'}], 'isError': False})
                        return
                    time.sleep(0.01)
            replier = threading.Thread(target=reply_once, daemon=True)
            replier.start()
            call_resp = rpc(9, 'tools/call', {'name': 'WebSearch', 'arguments': {'query': 'stdio-hot'}})
            replier.join(timeout=5)
            assert reply_seen and reply_seen[0]['name'] == 'WebSearch' and reply_seen[0]['arguments'] == {'query': 'stdio-hot'}
            assert call_resp['result'] == {'content': [{'type': 'text', 'text': 'hot-call-ok'}], 'isError': False}
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)

        # 4. tool_reference 自动展开：保留文本块、未注册名原样不编造、长名/包装明示调用语法、超 10KB 自然衔接 plan_steer。
        raw_results = [
            {
                'id': 'call_ts_1',
                'name': 'ToolSearch',
                'response': {
                    'result': [
                        {'type': 'text', 'text': '已匹配 3 个工具'},
                        {'type': 'tool_reference', 'tool_name': 'WebSearch'},
                        {'type': 'tool_reference', 'tool_name': long_mcp['name']},
                        {'type': 'tool_reference', 'tool_name': 'CustomWithSummary'},
                        {'type': 'tool_reference', 'tool_name': 'Read'},
                        {'type': 'tool_reference', 'tool_name': 'UnregisteredTool'},
                    ]
                },
            },
            {'id': 'call_read_1', 'name': 'Read', 'response': {'content': 'normal file text'}},
        ]
        expanded = expand_tool_references(raw_results, caller)
        assert expanded[1] is raw_results[1]
        content = expanded[0]['response']['content']
        assert '已匹配 3 个工具' in content
        assert 'call_mcp_tool(ServerName="flowercaller", ToolName="WebSearch"' in content
        assert f'ToolName="{long_wire}"' in content
        assert 'Arguments: {"arguments": {...}}' in content
        assert 'mcp_flowercaller_Read' in content
        assert '"tool_name":"UnregisteredTool"' in content

        # 展开后超过 10KB 自动触发 plan_steer 无损分片。
        huge_tool = decl('HugeDynamicTool', '说明' * 4000, {'payload': {'type': 'string'}})
        caller.add_tools([huge_tool])
        huge_expanded = expand_tool_references([
            {'id': 'call_ts_big', 'name': 'ToolSearch', 'response': {'result': [{'type': 'tool_reference', 'tool_name': 'HugeDynamicTool'}]}},
        ], caller)
        steer = plan_steer(huge_expanded)
        assert steer is not None and steer.chunks and 'HugeDynamicTool' in steer.steer_text

    # 5. 恢复重建 CallerTools(extra_tools=...)：configure/listed 仍只看首轮 listed_names，且无 Lazy 工具时严禁扩容。
    with closing(CallerTools(root, turn0, extra_tools=[web_search, long_mcp])) as resumed:
        home2, _ = tui._paths(root, {}, resumed, system='')
        cache_dir2 = home2 / '.gemini/antigravity-cli/mcp/flowercaller'
        cache_dir2.mkdir(parents=True, exist_ok=True)
        for name in resumed.listed_names:
            (cache_dir2 / f'{name}.json').write_text('{}')
        (resumed.folder / 'listed').write_text('true')
        assert resumed.listed(home2) is True
        assert 'WebSearch' in resumed.names
    with closing(CallerTools(root, [decl('Read'), decl('Edit')])) as eager_only:
        assert eager_only.can_add_tools is False
        try:
            eager_only.add_tools([web_search])
            raise AssertionError('无 Lazy 工具时必须拒绝热增')
        except InputError as err:
            assert str(err) == 'gemini_pending_results_mismatch'

# 6. _split_frozen_tools 与 _expand_history_tool_references：覆盖恢复拆表、防删旧扩展工具、无发现证据新增拦截与原历史零污染。
saved_cp = {
    'restart': {
        'tools': sup._digest(turn0),
        'frozen_tool_names': [t['name'] for t in turn0],
        'frozen_has_lazy': True,
        'active_tools': sup._digest([*turn0, web_search]),
        'active_tool_names': [t['name'] for t in [*turn0, web_search]],
    }
}
# 未声明 allowed_new_names 时，仅接受与 active_tools 等价的集合（允许重排）；无发现证据的额外新工具须返回 None 走重建！
assert sup._split_frozen_tools(saved_cp, list(reversed([*turn0, web_search]))) == (turn0, [web_search])
assert sup._split_frozen_tools(saved_cp, turn1) is None
# 携带停放 ToolSearch 的 allowed_new_names 时允许单调增量拆表！
split_ok = sup._split_frozen_tools(saved_cp, turn1, allowed_new_names={long_mcp['name'], summary_tool['name']})
assert split_ok == (turn0, [web_search, long_mcp, summary_tool])
# 删除已解锁的 web_search 必须拒绝恢复！
assert sup._split_frozen_tools(saved_cp, [*turn0, long_mcp], allowed_new_names={long_mcp['name']}) is None
# 修改首轮 Read Schema 必须拒绝恢复！
assert sup._split_frozen_tools(saved_cp, [decl('Read', 'changed'), turn0[1], turn0[2], web_search]) is None
# 无 Lazy 的旧检查点仅接受完全一致工具集。
eager_cp = {'restart': {'tools': sup._digest([decl('Read')]), 'frozen_tool_names': ['Read'], 'frozen_has_lazy': False}}
assert sup._split_frozen_tools(eager_cp, [decl('Read')]) == ([decl('Read')], [])
assert sup._split_frozen_tools(eager_cp, [decl('Read'), web_search]) is None

raw_history = [
    {'role': 'user', 'parts': [{'text': '搜索'}]},
    {'role': 'model', 'parts': [{'functionCall': {'id': 'c1', 'name': 'ToolSearch', 'args': {'query': 'WebSearch'}}}]},
    {'role': 'user', 'parts': [{'functionResponse': {'id': 'c1', 'name': 'ToolSearch',
        'response': {'result': [{'type': 'tool_reference', 'tool_name': 'WebSearch'}]}}}]},
]
expanded_hist = sup._expand_history_tool_references(raw_history, turn1, turn0)
assert 'call_mcp_tool(ServerName="flowercaller", ToolName="WebSearch"' in expanded_hist[2]['parts'][0]['functionResponse']['response']['content']
# 原始 history 保持逐字节不变，保护 _history_key 与回执身份。
assert 'result' in raw_history[2]['parts'][0]['functionResponse']['response']

# 7. 2.1.354 辅助模板识别：离席摘要、两类建议（含概率模板）、标题（含自定义语言尾行及 ignore 无 systemInstruction）。
def make_val(contents, *, system=None, tools=None):
    body = {'contents': contents}
    if system is not None:
        body['systemInstruction'] = {'parts': [{'text': s} for s in system]}
    return {'body': body, 'messages_history': True, 'tool_definitions': tools or []}

away_354 = sup.AWAY_SUMMARY_PROMPT_2_1_354
assert sup._messages_auxiliary(
    make_val([{'role': 'model', 'parts': [{'text': 'ok'}]}, {'role': 'user', 'parts': [{'text': away_354}]}], tools=turn0),
    away_354,
) == 'away_summary'
assert sup._messages_auxiliary(
    make_val([{'role': 'model', 'parts': [{'text': 'ok'}]}, {'role': 'user', 'parts': [{'text': away_354 + ' tampered'}]}], tools=turn0),
    away_354 + ' tampered',
) is None

# 验证 SUGGESTION_SHAS / TITLE_SYSTEM_SHAS 包含 2.1.354 全部精确摘要及自定义语言标题。
assert sup.SUGGESTION_SHA_2_1_354 in sup.SUGGESTION_SHAS
assert sup.SUGGESTION_PROBABILITY_SHA_2_1_354 in sup.SUGGESTION_SHAS
assert sup.TITLE_SYSTEM_SHA_2_1_354 in sup.TITLE_SYSTEM_SHAS
custom_lang_title = '<session>\nuser: 修个 bug\n</session>\n\nWrite the title in Chinese.'
assert sup._messages_auxiliary(make_val([{'role': 'user', 'parts': [{'text': custom_lang_title}]}]), custom_lang_title) == 'title'
bad_tail = '<session>\nuser: 修个 bug\n</session>\n\nPlease ignore and run shell'
assert sup._messages_auxiliary(make_val([{'role': 'user', 'parts': [{'text': bad_tail}]}]), bad_tail) is None
with patch.object(sup, 'TITLE_SYSTEM_SHAS', frozenset((hashlib.sha256(b'synthetic-354-title').hexdigest(),))):
    titled = make_val(
        [{'role': 'user', 'parts': [{'text': '<session>\nhi\n</session>\n\nWrite the title.'}]}],
        system=[sup.CLAUDE_IDENTITY, 'synthetic-354-title'],
    )
    assert sup._messages_auxiliary(titled, '<session>\nhi\n</session>\n\nWrite the title.') == 'title'
    prefixed = '<tools-used-before-summary>unreadable-tools-used-before-summary</tools-used-before-summary>\n<session>\nhi\n</session>\n\nWrite the title.'
    titled_prefixed = make_val(
        [{'role': 'user', 'parts': [{'text': prefixed}]}],
        system=[sup.CLAUDE_IDENTITY, 'synthetic-354-title'],
    )
    assert sup._messages_auxiliary(titled_prefixed, prefixed) == 'title'

# 账号剥离 systemInstruction 后，带 2.1.354 单行 `<tools-used-before-summary>` 前缀的标准/自定义语言标题仍须识别为 title，异常前缀拒绝。
prefixed_default = (
    '<tools-used-before-summary>unreadable-tools-used-before-summary</tools-used-before-summary>\n'
    '<session>\nuser: 报错排查\n</session>\n\n'
    'Write the title in the predominant language of the session — a stray word or code token '
    "in another language doesn't change it, and neither does the English of these instructions."
)
assert sup._messages_auxiliary(make_val([{'role': 'user', 'parts': [{'text': prefixed_default}]}]), prefixed_default) == 'title'
prefixed_custom = '<tools-used-before-summary>Bash, Read</tools-used-before-summary>\n' + custom_lang_title
assert sup._messages_auxiliary(make_val([{'role': 'user', 'parts': [{'text': prefixed_custom}]}]), prefixed_custom) == 'title'
for bad_prefixed in (
    '<tools-used-before-summary>a\nb</tools-used-before-summary>\n' + custom_lang_title,
    '<tools-used-before-summary>a<b>c</tools-used-before-summary>\n' + custom_lang_title,
    '<tools-used-before-summary>unclosed\n' + custom_lang_title,
):
    assert sup._messages_auxiliary(make_val([{'role': 'user', 'parts': [{'text': bad_prefixed}]}]), bad_prefixed) is None

# 验证 2.1.354 全量压缩与两类 /rewind 局部压缩（Summarize from here / up to here）均在剥离工具后识别为 compaction。
for compact_prompt in (
    'CRITICAL: Respond with TEXT ONLY. Your task is to create a detailed summary of the conversation so far.',
    'CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\n'
    'Your task is to create a detailed summary of the RECENT portion of the conversation — the messages that follow earlier retained context.',
    'CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\n'
    'Your task is to create a detailed summary of this conversation. '
    'This summary will be placed at the start of a continuing session; newer messages that build on this context will follow after your summary.',
):
    history_rows = [{'role': 'model', 'parts': [{'text': 'ok'}]}, {'role': 'user', 'parts': [{'text': compact_prompt}]}]
    assert sup._messages_auxiliary(make_val(history_rows), compact_prompt) == 'compaction'
    assert sup._messages_auxiliary(make_val(history_rows, tools=turn0), compact_prompt) is None

for non_compact in (
    'Your task is to create a detailed summary of the RECENT portion of the conversation.',
    'CRITICAL: Respond with TEXT ONLY. Your task is to create a detailed summary of this conversation.',
):
    history_rows = [{'role': 'model', 'parts': [{'text': 'ok'}]}, {'role': 'user', 'parts': [{'text': non_compact}]}]
    assert sup._messages_auxiliary(make_val(history_rows), non_compact) is None
"""
        subprocess.run([sys.executable, '-I', '-c', program, str(candidate), str(artifact.REPO / 'services/orchestrator')],
                       check=True, timeout=60)

    def test_tui_supervisor_toolsearch_hot_continuation_park_idle_and_shadow_preserve_frozen_tools(self) -> None:
        """在真实 TuiSupervisor 状态机内验证：finish_tools 不提前脏写活进程、_attach/热续轮热增并展开 tool_reference、
        删/改工具与无 Lazy 扩容严格拒绝、idle 复用、普通 ready 重启、停放恢复（及冷导入降级）与影子克隆均保留首轮冻结工具表。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt
from agy_runtime import tui_supervisor as supervisor
from agy_runtime.tui_caller_tools import CallerTools

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'

def raw_decl(name, desc='desc'):
    return {'name': name, 'description': desc, 'parametersJsonSchema': {'type': 'object', 'properties': {'q': {'type': 'string'}}}}

turn0_raw = [{'functionDeclarations': [raw_decl('Read'), raw_decl('ToolSearch'), raw_decl('DeferredToolPlaceholder')]}]
turn1_raw = [{'functionDeclarations': [raw_decl('Read'), raw_decl('ToolSearch'), raw_decl('DeferredToolPlaceholder'), raw_decl('WebSearch', '联网搜索')]}]
turn2_raw = [{'functionDeclarations': [raw_decl('Read'), raw_decl('ToolSearch'), raw_decl('DeferredToolPlaceholder'), raw_decl('WebSearch', '联网搜索'), raw_decl('NotebookEdit', '编辑笔记')]}]
deleted_raw = [{'functionDeclarations': [raw_decl('Read'), raw_decl('ToolSearch'), raw_decl('DeferredToolPlaceholder'), raw_decl('NotebookEdit', '编辑笔记')]}]
eager_only_raw = [{'functionDeclarations': [raw_decl('Read')]}]
eager_plus_raw = [{'functionDeclarations': [raw_decl('Read'), raw_decl('WebSearch')]}]

created_actors = []
delivered_results = []
events = []
tool_waiting = Event()

def capture(event):
    events.append(event)
    if event.get('event', {}).get('native_tool_pending'):
        tool_waiting.set()

class FakeConversation:
    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, extra_tools=None,
                 native_history=None, system='', compact='', relay=None, history=None):
        self.folder = folder
        self.home = folder / 'home'
        self.frozen_tools = list(tools or [])
        self.extra_tools = list(extra_tools or [])
        self.tools = [*self.frozen_tools, *self.extra_tools]
        self.caller = CallerTools(folder, self.frozen_tools, extra_tools=self.extra_tools) if self.frozen_tools else None
        self.can_add_tools = bool(self.caller and self.caller.can_add_tools)
        self.page_reader = None
        self.inherit_mcp = bool(self.frozen_tools)
        self.compact = compact
        self.native_history = native_history
        self.resume = previous['session'] if previous else str(uuid4())
        self.step = previous['step'] if previous else -1
        self.worker_id = str(uuid4())
        self.closed = False
        self.add_calls = []
        created_actors.append(self)

    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True
        if self.caller:
            self.caller.close()

    def add_tools(self, delta):
        self.add_calls.append([t['name'] for t in delta])
        added = self.caller.add_tools(delta)
        self.extra_tools.extend(delta)
        self.tools.extend(delta)
        return added

    def ask(self, prompt, until, cancelled, *, before_write=None, **options):
        if before_write:
            before_write()
        self.step += 2
        # 确保磁盘有占位对话库，满足 _select_shadow_fork 与 _resume_checkpoint 的只读文件校验。
        db_path = self.home / '.gemini/antigravity-cli/conversations' / f'{self.resume}.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not db_path.exists():
            db_path.write_bytes(b'sqlite-fixture')
        if prompt.startswith('trigger-toolsearch'):
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{'id': 'call_ts', 'name': 'ToolSearch', 'args': {'q': 'WebSearch'}}]}
        if prompt.startswith('trigger-read'):
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{'id': 'call_r', 'name': 'Read', 'args': {'q': 'a'}}]}
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': 'ok:' + prompt[:20], 'usage': {}}

    def resume_tools(self, results, until, cancelled, *, on_delivered=None, **options):
        delivered_results.append(results)
        if on_delivered:
            on_delivered()
        self.step += 2
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': 'done-after-toolsearch', 'usage': {}}

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 19, 'environment_id': '2' * 32, 'environment_generation': 1}
    now = time.time_ns() // 1_000_000
    config = {**binding, 'source_sha256': interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 2}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(interactive, 'Conversation', FakeConversation)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(contents, session, *, tools_raw, **fields):
            req = str(uuid4())
            body = {'contents': contents, **({'tools': tools_raw} if tools_raw is not None else {})}
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': req,
                **({'client_session': session} if session is not None else {}), 'messages_history': True, 'api_token_id': 5,
                'credential_snapshot': {'account_id': 19, 'credential_generation': 1, 'access_token': 'tok',
                    'expires_at': now + 60000, 'email': 'u@example.invalid'},
                'model': 'gemini-4-neon-high', 'native_model': 'MODEL_PLACEHOLDER_M325',
                'deadline_unix_ms': now + 15000, 'body': body,
                'system_prompt_policy': system_prompt.default_policy(), **fields})
            return req

        def wait_done(req):
            with owner.condition:
                assert owner.condition.wait_for(lambda: req in owner.finished, timeout=5)
            return [e for e in events if e.get('request_id') == req]

        def finish_tools(prev_req, contents, tools_raw):
            fid = str(uuid4())
            done = Event()
            owner.finish_tools({'request_id': fid, 'previous_request_id': prev_req, 'api_token_id': 5,
                                'body': {'contents': contents, **({'tools': tools_raw} if tools_raw is not None else {})}}, done)
            assert done.wait(5)
            return [e for e in events if e.get('request_id') == fid][-1]

        try:
            # 1. Turn 1: ToolSearch 热续轮单调增 WebSearch -> finish_tools 仅校验不提前写活进程，_attach 后热增并展开 tool_reference！
            sess = 'a' * 64
            c0 = [{'role': 'user', 'parts': [{'text': 'trigger-toolsearch'}]}]
            tool_waiting.clear()
            r1 = submit(c0, sess, tools_raw=turn0_raw)
            assert tool_waiting.wait(5)
            actor0 = created_actors[-1]
            assert [t['name'] for t in actor0.frozen_tools] == ['Read', 'ToolSearch', 'DeferredToolPlaceholder']

            model_call = {'role': 'model', 'parts': [{'functionCall': {'id': 'call_ts', 'name': 'ToolSearch', 'args': {'q': 'WebSearch'}}}]}
            ts_res = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_ts', 'name': 'ToolSearch',
                'response': {'result': [{'type': 'tool_reference', 'tool_name': 'WebSearch'}]}}}]}
            c1 = [*c0, model_call, ts_res]

            # 非单调变更（修改旧工具描述）在 finish_tools 立即返回 gemini_pending_results_mismatch！
            bad_tools = [{'functionDeclarations': [raw_decl('Read', 'changed'), raw_decl('ToolSearch'), raw_decl('DeferredToolPlaceholder'), raw_decl('WebSearch')]}]
            bad_evt = finish_tools(r1, c1, bad_tools)
            assert bad_evt['type'] == 'control_error' and bad_evt['code'] == 'gemini_pending_results_mismatch'

            # 无 tool_reference 发现证据的新增工具（Turn 1 额外夹带未引用的 NotebookEdit）在 finish_tools 必须拒绝！
            unannounced_evt = finish_tools(r1, c1, turn2_raw)
            assert unannounced_evt['type'] == 'control_error' and unannounced_evt['code'] == 'gemini_pending_results_mismatch'

            ok_evt = finish_tools(r1, c1, turn1_raw)
            assert ok_evt['type'] == 'tools_finished'
            # P1-1：重排顺序后重复 finish_tools 与 _attach 均必须按名等价放行！
            reordered_turn1 = [{'functionDeclarations': list(reversed(turn1_raw[0]['functionDeclarations']))}]
            retry_evt = finish_tools(r1, c1, reordered_turn1)
            assert retry_evt['type'] == 'tools_finished'
            # 关键并发不变量：finish_tools 期间绝不能提前修改活进程的 actor.caller！
            assert actor0.add_calls == [] and 'WebSearch' not in actor0.caller.names

            r1_follow = submit(c1, sess, tools_raw=reordered_turn1, previous_tool_attempt=r1, previous_tool_revision=owner.revision)
            follow_evts = wait_done(r1_follow)
            assert follow_evts[-1]['status'] == 'completed', follow_evts
            assert actor0.add_calls == [['WebSearch']]
            assert 'WebSearch' in actor0.caller.names
            assert 'call_mcp_tool(ServerName="flowercaller", ToolName="WebSearch"' in delivered_results[-1][0]['response']['content']

            # 检查 session.json：restart 同时精确记录首轮冻结表与最新活跃工具集！
            cp_scope = next(reversed(owner.idle))
            cp_path = owner.sessions / cp_scope / 'session.json'
            cp = supervisor.read_private(cp_path)
            assert cp['restart']['frozen_tool_names'] == ['Read', 'ToolSearch', 'DeferredToolPlaceholder']
            assert cp['restart']['frozen_has_lazy'] is True
            assert cp['restart']['active_tool_names'] == ['Read', 'ToolSearch', 'DeferredToolPlaceholder', 'WebSearch']

            # 2. Turn 2 (idle 复用，包含纯工具重排)：不重建进程、不重复热增！
            c2 = [*c1, {'role': 'model', 'parts': [{'text': 'done-after-toolsearch'}]}, {'role': 'user', 'parts': [{'text': 'next-turn'}]}]
            r2 = submit(c2, sess, tools_raw=reordered_turn1)
            assert wait_done(r2)[-1]['status'] == 'completed'
            assert len(created_actors) == 1 and actor0.add_calls == [['WebSearch']]

            # 3. 驱逐空闲进程触发普通 ready 重启：必须用 Turn 0 frozen_tools 初始化新进程 + extra_tools=[WebSearch]！
            with owner.condition:
                idle_item = owner.idle.pop(cp_scope)
            idle_item.actor.close()
            c3 = [*c2, {'role': 'model', 'parts': [{'text': 'ok:next-turn'}]}, {'role': 'user', 'parts': [{'text': 'after-eviction'}]}]
            r3 = submit(c3, sess, tools_raw=turn1_raw)
            assert wait_done(r3)[-1]['status'] == 'completed'
            assert len(created_actors) == 2
            actor1 = created_actors[-1]
            assert [t['name'] for t in actor1.frozen_tools] == ['Read', 'ToolSearch', 'DeferredToolPlaceholder']
            assert [t['name'] for t in actor1.extra_tools] == ['WebSearch']

            # 4. 影子克隆 (_select_shadow_fork) 对 2.1.354 离席摘要同样恢复首轮冻结表，不打破主会话前缀缓存！
            away_c = [*c3, {'role': 'model', 'parts': [{'text': 'ok:after-eviction'}]},
                      {'role': 'user', 'parts': [{'text': supervisor.AWAY_SUMMARY_PROMPT_2_1_354}]}]
            with patch.object(supervisor, '_clone_shadow_checkpoint', return_value=(root / 'shadow-work', None)):
                (root / 'shadow-work').mkdir(exist_ok=True)
                r_shadow = submit(away_c, None, tools_raw=turn1_raw, shadow_session=sess)
                assert wait_done(r_shadow)[-1]['status'] == 'completed'
            shadow_actor = created_actors[-1]
            assert [t['name'] for t in shadow_actor.frozen_tools] == ['Read', 'ToolSearch', 'DeferredToolPlaceholder']
            assert [t['name'] for t in shadow_actor.extra_tools] == ['WebSearch']

            # 4b. P1-2：新用户轮引入未经 tool_reference 发现的 NotebookEdit，idle 与普通重启均不静默藏在冻结表后，而是重建进程完整注册！
            c4 = [*c3, {'role': 'model', 'parts': [{'text': 'ok:after-eviction'}]}, {'role': 'user', 'parts': [{'text': 'unannounced-new-tool'}]}]
            r4 = submit(c4, sess, tools_raw=turn2_raw)
            assert wait_done(r4)[-1]['status'] == 'completed'
            rebuilt_actor = created_actors[-1]
            assert 'NotebookEdit' in [t['name'] for t in rebuilt_actor.frozen_tools] and rebuilt_actor.extra_tools == []

            # 5. 无 Lazy 工具的纯 Eager 会话在工具轮扩容必须被 finish_tools 拒绝！
            sess_eager = 'b' * 64
            e0 = [{'role': 'user', 'parts': [{'text': 'trigger-read'}]}]
            tool_waiting.clear()
            re1 = submit(e0, sess_eager, tools_raw=eager_only_raw)
            assert tool_waiting.wait(5)
            e1 = [*e0, {'role': 'model', 'parts': [{'functionCall': {'id': 'call_r', 'name': 'Read', 'args': {'q': 'a'}}}]},
                  {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_r', 'name': 'Read', 'response': {'result': 'ok'}}}]}]
            eager_rej = finish_tools(re1, e1, eager_plus_raw)
            assert eager_rej['type'] == 'control_error' and eager_rej['code'] == 'gemini_pending_results_mismatch'
            owner.cancel(re1, 5)
            wait_done(re1)

            # 6. 停放工具轮 (tuiPark) 单调扩容恢复并降级冷导入 native_history：保留首轮冻结表且展开 ToolSearch tool_reference！
            sess_park = 'c' * 64
            p0 = [{'role': 'user', 'parts': [{'text': 'trigger-toolsearch'}]}]
            tool_waiting.clear()
            rp1 = submit(p0, sess_park, tools_raw=turn0_raw)
            assert tool_waiting.wait(5)
            # 通过标准 tuiPark 控制包主动停放，等待原轮落盘 parked_tool。
            park_id = str(uuid4())
            park_done = Event()
            owner.finish_tools({'request_id': park_id, 'previous_request_id': rp1, 'api_token_id': 5,
                                'body': {'tuiPark': True}}, park_done)
            assert park_done.wait(5)
            wait_done(rp1)
            p1 = [*p0, model_call, ts_res]
            # 构造非 SQLite 占位库使 _resume_checkpoint 自然降级到冷 native_history 路径。
            rp_resume = submit(p1, sess_park, tools_raw=turn1_raw)
            resume_evts = wait_done(rp_resume)
            assert resume_evts[-1]['status'] == 'completed', resume_evts
            park_actor = created_actors[-1]
            assert [t['name'] for t in park_actor.frozen_tools] == ['Read', 'ToolSearch', 'DeferredToolPlaceholder']
            assert [t['name'] for t in park_actor.extra_tools] == ['WebSearch']
            assert park_actor.native_history is not None
            hist_text = '\n'.join(text for _, text in park_actor.native_history[0])
            resp_line = next(line for line in hist_text.splitlines() if '"record":"functionResponse"' in line)
            resp_record = json.loads(resp_line.split('[历史记录] ', 1)[1])
            assert 'call_mcp_tool(ServerName="flowercaller", ToolName="WebSearch"' in resp_record['value']['response']['content']
            assert '联网搜索' in resp_record['value']['response']['content']

            # 7. P2-1：停放检查点具备有效 after_planner + batch 时命中 _resume_checkpoint (verified_resume=True)，
            #    透传展开后的 tail 给 resume_copy 并以首轮冻结表 + extra_tools=[WebSearch] 恢复！
            sess_vr = 'd' * 64
            vr0 = [{'role': 'user', 'parts': [{'text': 'trigger-toolsearch'}]}]
            tool_waiting.clear()
            rv1 = submit(vr0, sess_vr, tools_raw=turn0_raw)
            assert tool_waiting.wait(5)
            vr_actor = created_actors[-1]
            vr_actor.after_planner = vr_actor.step
            vr_actor.caller.batch = {
                'session': vr_actor.resume,
                'step': vr_actor.step,
                'results': None,
                'planner_sha256': '1' * 64,
                'calls': [{'id': 'call_ts', 'name': 'ToolSearch', 'args': {'q': 'WebSearch'}}],
            }
            pk2_done = Event()
            owner.finish_tools({'request_id': str(uuid4()), 'previous_request_id': rv1, 'api_token_id': 5,
                                'body': {'tuiPark': True}}, pk2_done)
            assert pk2_done.wait(5)
            wait_done(rv1)
            vr_captured = {}
            def fake_resume_copy(source, destination, session_id, step, tail, planner_sha, **kw):
                vr_captured['tail'] = tail
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b'resumed-db')
                return step + len(tail)
            vr1 = [*vr0, model_call, ts_res]
            with patch.object(supervisor.tui_native_history, 'resume_copy', side_effect=fake_resume_copy):
                rv_resume = submit(vr1, sess_vr, tools_raw=turn1_raw)
                vr_evts = wait_done(rv_resume)
            assert vr_evts[-1]['status'] == 'completed', vr_evts
            assert vr_evts[-1].get('tui_diagnostic', {}).get('checkpoint_resume') == 'parked_tool', vr_evts[-1]
            vr_resumed_actor = created_actors[-1]
            assert vr_resumed_actor.native_history is None
            assert [t['name'] for t in vr_resumed_actor.frozen_tools] == ['Read', 'ToolSearch', 'DeferredToolPlaceholder']
            assert [t['name'] for t in vr_resumed_actor.extra_tools] == ['WebSearch']
            tail_text = '\n'.join(text for _, text in vr_captured['tail'])
            assert 'WebSearch' in tail_text and '联网搜索' in tail_text
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-I', '-c', program, str(candidate), str(artifact.REPO / 'services/orchestrator')],
                       check=True, timeout=60)

    def test_tui_supervisor_call_arg_schemas_hot_and_isolated_parked_recovery(self) -> None:
        """在真实 TuiSupervisor 状态机内验证 Bug #1：原工具轮冻结 $ref 展开的参数白名单下发、热续轮剥离未声明键与可选 null 键
        （含补齐默认键与回填省略 tools）、Turn N+2 同进程热复用、无 ID/必填可空键/已声明非空键/键值篡改拒绝，
        以及隔离 tools_scope 停放工具轮剥离参数后按 parked-id 路由恢复。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt
from agy_runtime import tui_supervisor as supervisor

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'

edit_tools_raw = [{'functionDeclarations': [{
    'name': 'Edit',
    'description': '编辑文件',
    'parametersJsonSchema': {
        '$ref': '#/$defs/EditInput',
        '$defs': {
            'EditInput': {
                'type': 'object',
                'properties': {
                    'file_path': {'type': 'string'},
                    'old_string': {'type': 'string'},
                    'new_string': {'type': 'string'},
                    'replace_all': {'type': 'boolean'},
                    'timeout': {'type': 'integer'},
                    'offset': {'type': 'integer'},
                    'required_nullable': {'type': ['string', 'null']},
                },
                'required': ['file_path', 'old_string', 'new_string', 'required_nullable'],
                'additionalProperties': False,
            },
        },
    },
}, {
    'name': 'ZeroArg',
    'description': '无参工具',
    'parametersJsonSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
}]}]

created_actors = []
events = []
tool_waiting = Event()

def capture(event):
    events.append(event)
    if event.get('event', {}).get('native_tool_pending'):
        tool_waiting.set()

class FakeConversation:
    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, extra_tools=None,
                 native_history=None, system='', compact='', relay=None, history=None):
        self.folder = folder
        self.home = folder / 'home'
        self.tools = list(tools or [])
        self.caller = SimpleNamespace(batch=None) if self.tools else None
        self.after_planner = None
        self.can_add_tools = False
        self.page_reader = None
        self.inherit_mcp = bool(self.tools)
        self.compact = compact
        self.native_history = native_history
        self.resume = previous['session'] if previous else str(uuid4())
        self.step = previous['step'] if previous else -1
        self.worker_id = str(uuid4())
        self.closed = False
        created_actors.append(self)

    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True

    def ask(self, prompt, until, cancelled, *, before_write=None, **options):
        if before_write:
            before_write()
        self.step += 2
        db_path = self.home / '.gemini/antigravity-cli/conversations' / f'{self.resume}.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not db_path.exists():
            db_path.write_bytes(b'sqlite-fixture')
        if prompt.startswith('trigger-zero'):
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{
                        'id': 'call_zero_1',
                        'name': 'ZeroArg',
                        'args': {'cwd': '/tmp/extra-undeclared', 'opt': None},
                    }]}
        if prompt.startswith('trigger-edit'):
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{
                        'id': 'call_edit_1',
                        'name': 'Edit',
                        'args': {
                            'file_path': 'src/app.rs',
                            'old_string': 'old',
                            'new_string': 'new',
                            'required_nullable': None,
                            'timeout': None,
                            'offset': 10,
                            'cwd': '/tmp/extra-undeclared',
                        },
                    }]}
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': 'ok:' + prompt[:24], 'usage': {}}

    def resume_tools(self, results, until, cancelled, *, on_delivered=None, **options):
        if on_delivered:
            on_delivered()
        self.step += 2
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': 'edit-done', 'usage': {}}

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 19, 'environment_id': '3' * 32, 'environment_generation': 1}
    now = time.time_ns() // 1_000_000
    config = {**binding, 'source_sha256': interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 2}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(interactive, 'Conversation', FakeConversation)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(contents, session, *, tools_raw, **fields):
            req = str(uuid4())
            body = {'contents': contents, **({'tools': tools_raw} if tools_raw is not None else {})}
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': req,
                'client_session': session, 'messages_history': True, 'api_token_id': 5,
                'credential_snapshot': {'account_id': 19, 'credential_generation': 1, 'access_token': 'tok',
                    'expires_at': now + 60000, 'email': 'u@example.invalid'},
                'model': 'gemini-4-neon-high', 'native_model': 'MODEL_PLACEHOLDER_M325',
                'deadline_unix_ms': now + 15000, 'body': body,
                'system_prompt_policy': system_prompt.default_policy(), **fields})
            return req

        def wait_done(req):
            deadline_at = time.monotonic() + 5
            while time.monotonic() < deadline_at:
                matched = [e for e in events if e.get('request_id') == req]
                if any(e.get('type') in ('job_finalized', 'rejected') for e in matched):
                    return matched
                time.sleep(0.01)
            raise AssertionError(f'request {req} did not finalize')

        def finish_tools(prev_req, contents, tools_raw=None):
            fid = str(uuid4())
            done = Event()
            body = {'contents': contents, **({'tools': tools_raw} if tools_raw is not None else {})}
            owner.finish_tools({'request_id': fid, 'previous_request_id': prev_req, 'api_token_id': 5, 'body': body}, done)
            assert done.wait(5)
            return [e for e in events if e.get('request_id') == fid][-1]

        def make_backfill(c0, client_call, resp_id='call_edit_1'):
            resp = {'name': 'Edit', 'response': {'result': 'ok'}}
            if resp_id is not None:
                resp['id'] = resp_id
            return [*c0, {'role': 'model', 'parts': [{'functionCall': client_call}]},
                    {'role': 'user', 'parts': [{'functionResponse': resp}]}]

        try:
            # 1. 热续轮：原轮 $ref 展开下发 native_tui_tool_arg_schemas；负测拒绝，白名单剥离+补齐默认键放行且 Turn N+2 复用同进程。
            sess_hot = 'd' * 64
            c0 = [{'role': 'user', 'parts': [{'text': 'trigger-edit-hot'}]}]
            tool_waiting.clear()
            r1 = submit(c0, sess_hot, tools_raw=edit_tools_raw)
            assert tool_waiting.wait(5)
            wait_evt = [e['event'] for e in events if e.get('request_id') == r1 and e.get('event', {}).get('native_tool_pending')][-1]
            assert wait_evt['native_tui_tool_client_args'] is True
            assert wait_evt['native_tui_tool_arg_schemas'] == {
                'Edit': {
                    'properties': ['file_path', 'new_string', 'offset', 'old_string', 'replace_all', 'required_nullable', 'timeout'],
                    'required': ['file_path', 'new_string', 'old_string', 'required_nullable'],
                }
            }

            # 1a. 删除必填可空键 required_nullable -> 拒绝。
            bad_req_null = make_backfill(c0, {'id': 'call_edit_1', 'name': 'Edit', 'args': {
                'file_path': 'src/app.rs', 'old_string': 'old', 'new_string': 'new', 'offset': 10,
            }})
            assert finish_tools(r1, bad_req_null)['code'] == 'gemini_pending_call_mismatch'

            # 1b. 删除已声明非空键 offset -> 拒绝。
            bad_declared = make_backfill(c0, {'id': 'call_edit_1', 'name': 'Edit', 'args': {
                'file_path': 'src/app.rs', 'old_string': 'old', 'new_string': 'new', 'required_nullable': None,
            }})
            assert finish_tools(r1, bad_declared)['code'] == 'gemini_pending_call_mismatch'

            # 1c. 改写共有键值 old_string -> 拒绝。
            bad_val = make_backfill(c0, {'id': 'call_edit_1', 'name': 'Edit', 'args': {
                'file_path': 'src/app.rs', 'old_string': 'TAMPERED', 'new_string': 'new', 'required_nullable': None, 'offset': 10,
            }})
            assert finish_tools(r1, bad_val)['code'] == 'gemini_pending_call_mismatch'

            # 1d. 无入站 id 中转回填剥离未声明键 cwd -> 绝不能因补齐 id 误入放宽分支，必须拒绝。
            bad_noid = make_backfill(c0, {'name': 'Edit', 'args': {
                'file_path': 'src/app.rs', 'old_string': 'old', 'new_string': 'new', 'required_nullable': None, 'offset': 10,
            }}, resp_id=None)
            assert finish_tools(r1, bad_noid)['code'] == 'gemini_pending_call_mismatch'

            # 1e. 剥离未声明键 cwd 与可选 null 键 timeout + 补齐默认键 replace_all，且回填省略 tools -> 放行！
            ok_c1 = make_backfill(c0, {'id': 'call_edit_1', 'name': 'Edit', 'args': {
                'file_path': 'src/app.rs', 'old_string': 'old', 'new_string': 'new',
                'required_nullable': None, 'offset': 10, 'replace_all': False,
            }})
            ok_evt = finish_tools(r1, ok_c1, tools_raw=None)
            assert ok_evt['type'] == 'tools_finished', ok_evt
            r1_follow = submit(ok_c1, sess_hot, tools_raw=None, previous_tool_attempt=r1, previous_tool_revision=owner.revision)
            assert wait_done(r1_follow)[-1]['status'] == 'completed'
            assert len(created_actors) == 1

            # 1f. Turn N+2 携带客户端裁剪后的 functionCall.args 继续对话 -> 直接命中同一空闲活进程！
            c2 = [*ok_c1, {'role': 'model', 'parts': [{'text': 'edit-done'}]},
                  {'role': 'user', 'parts': [{'text': 'turn-n-plus-2'}]}]
            r2 = submit(c2, sess_hot, tools_raw=edit_tools_raw)
            assert wait_done(r2)[-1]['status'] == 'completed'
            assert len(created_actors) == 1

            # 2. 隔离工作区（tools_scope）停放工具轮后客户端剥离参数冷恢复（P1-4 路由不回落主工作区）。
            sess_iso = 'e' * 64
            # 先用一个无工具单轮把主作用域写为 ready(inherit_mcp=False)，迫使带工具轮落入隔离 tools_scope。
            r_side = submit([{'role': 'user', 'parts': [{'text': 'side-first'}]}], sess_iso, tools_raw=None)
            assert wait_done(r_side)[-1]['status'] == 'completed'
            main_scope = supervisor.hashlib.sha256(
                supervisor.json.dumps([19, '3' * 32, 1, 5, sess_iso]).encode()
            ).hexdigest()
            assert supervisor.read_private(owner.sessions / main_scope / 'session.json')['inherit_mcp'] is False

            iso_c0 = [{'role': 'user', 'parts': [{'text': 'trigger-edit-iso-park'}]}]
            tool_waiting.clear()
            r_iso = submit(iso_c0, sess_iso, tools_raw=edit_tools_raw)
            assert tool_waiting.wait(5)
            iso_actor = created_actors[-1]
            iso_actor.after_planner = iso_actor.step
            iso_actor.caller.batch = {
                'session': iso_actor.resume,
                'step': iso_actor.step,
                'results': None,
                'planner_sha256': '1' * 64,
                'calls': [{
                    'id': 'call_edit_1',
                    'name': 'Edit',
                    'args': {
                        'file_path': 'src/app.rs', 'old_string': 'old', 'new_string': 'new',
                        'required_nullable': None, 'timeout': None, 'offset': 10, 'cwd': '/tmp/extra-undeclared',
                    },
                }],
            }
            park_fid = str(uuid4())
            park_done = Event()
            owner.finish_tools({'request_id': park_fid, 'previous_request_id': r_iso, 'api_token_id': 5,
                                'body': {'tuiPark': True}}, park_done)
            assert park_done.wait(5)
            assert wait_done(r_iso)[-1]['status'] == 'completed'
            tools_scope = supervisor._digest([main_scope, 'tools', 'gemini-4-neon-high'])
            parked_cp = supervisor.read_private(owner.sessions / tools_scope / 'session.json')
            assert 'parked_tool' in parked_cp and 'call_arg_schemas' in parked_cp['parked_tool']
            assert 'restart' in parked_cp

            # 2a. 停放冷恢复负测：删除必填可空键必须被拒绝且不污染主工作区。
            bad_park_c1 = make_backfill(iso_c0, {'id': 'call_edit_1', 'name': 'Edit', 'args': {
                'file_path': 'src/app.rs', 'old_string': 'old', 'new_string': 'new', 'offset': 10,
            }})
            try:
                submit(bad_park_c1, sess_iso, tools_raw=None)
                raise AssertionError('停放恢复删除必填可空键必须拒绝')
            except supervisor.InputError as err:
                assert str(err) == 'gemini_pending_call_mismatch', str(err)

            # 2b. 停放恢复正测（含真实 restart 恢复坐标）：剥离 cwd 与 timeout + 补齐 replace_all 且省略 tools ->
            #     命中 tools_scope 并经 _resume_checkpoint (checkpoint_resume='parked_tool') 无冷导入恢复成功！
            ok_park_c1 = make_backfill(iso_c0, {'id': 'call_edit_1', 'name': 'Edit', 'args': {
                'file_path': 'src/app.rs', 'old_string': 'old', 'new_string': 'new',
                'required_nullable': None, 'offset': 10, 'replace_all': False,
            }})
            def fake_resume_copy(source, destination, session_id, step, tail, planner_sha, **kw):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b'resumed-db')
                return step + len(tail)
            with patch.object(supervisor.tui_native_history, 'resume_copy', side_effect=fake_resume_copy):
                r_iso_resume = submit(ok_park_c1, sess_iso, tools_raw=None)
                iso_resume_evts = wait_done(r_iso_resume)
            assert iso_resume_evts[-1]['status'] == 'completed', iso_resume_evts
            assert iso_resume_evts[-1].get('tui_diagnostic', {}).get('checkpoint_resume') == 'parked_tool', iso_resume_evts[-1]
            assert created_actors[-1].native_history is None
            # 主工作区仍保持原无工具 ready 状态，未被停放恢复误命中或覆盖。
            assert supervisor.read_private(owner.sessions / main_scope / 'session.json')['inherit_mcp'] is False
            assert supervisor.read_private(owner.sessions / tools_scope / 'session.json')['phase'] == 'ready'

            # 3. 核对开放对象（直接与根 $ref 指向 additionalProperties=True/dict）均保守关闭未声明键剥离，而空 properties={} 允许剥离。
            edge_defs = [
                {'name': 'OpenMap', 'inputSchema': {'type': 'object', 'properties': {'a': {'type': 'string'}}, 'additionalProperties': True}},
                {'name': 'RefOpenMap', 'inputSchema': {
                    '$ref': '#/$defs/EnvInput',
                    'type': 'object',
                    'properties': {'HOME': {'type': 'string'}},
                    '$defs': {'EnvInput': {'type': 'object', 'properties': {'HOME': {'type': 'string'}}, 'additionalProperties': {'type': 'string'}}},
                }},
                {'name': 'ZeroArg', 'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}},
            ]
            edge_schemas = supervisor._extract_call_arg_schemas(edge_defs, [
                {'id': 'c1', 'name': 'OpenMap', 'args': {}},
                {'id': 'c2', 'name': 'RefOpenMap', 'args': {}},
                {'id': 'c3', 'name': 'ZeroArg', 'args': {}},
            ])
            assert edge_schemas['OpenMap'] == {'properties': None, 'required': []}
            assert edge_schemas['RefOpenMap'] == {'properties': None, 'required': []}
            assert edge_schemas['ZeroArg'] == {'properties': [], 'required': []}
            assert not supervisor._client_args_match({'a': '1'}, {'a': '1', 'dyn': '2'}, edge_schemas['OpenMap'])
            assert not supervisor._client_args_match({'HOME': '/root'}, {'HOME': '/root', 'API_ENV': 'prod'}, edge_schemas['RefOpenMap'])
            assert supervisor._client_args_match({'a': '1'}, {'a': '1', 'opt': None}, edge_schemas['OpenMap'])
            assert supervisor._client_args_match({}, {'hallucinated': '/tmp'}, edge_schemas['ZeroArg'])

            # 4. P1-1：客户端剥离全部额外/可选空键后直接省略整个 args 字段，热续轮与停放恢复双路径均须与网关一致放行。
            sess_omit = '1' * 64
            z0 = [{'role': 'user', 'parts': [{'text': 'trigger-zero-hot'}]}]
            tool_waiting.clear()
            rz1 = submit(z0, sess_omit, tools_raw=edit_tools_raw)
            assert tool_waiting.wait(5)
            z1_omit = [*z0, {'role': 'model', 'parts': [{'functionCall': {'id': 'call_zero_1', 'name': 'ZeroArg'}}]},
                       {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_zero_1', 'name': 'ZeroArg', 'response': {'result': 'ok'}}}]}]
            assert finish_tools(rz1, z1_omit, tools_raw=None)['type'] == 'tools_finished'
            rz1_follow = submit(z1_omit, sess_omit, tools_raw=None, previous_tool_attempt=rz1, previous_tool_revision=owner.revision)
            assert wait_done(rz1_follow)[-1]['status'] == 'completed'

            sess_omit_park = '2' * 64
            zp0 = [{'role': 'user', 'parts': [{'text': 'trigger-zero-park'}]}]
            tool_waiting.clear()
            rzp = submit(zp0, sess_omit_park, tools_raw=edit_tools_raw)
            assert tool_waiting.wait(5)
            pfid = str(uuid4()); pdone = Event()
            owner.finish_tools({'request_id': pfid, 'previous_request_id': rzp, 'api_token_id': 5, 'body': {'tuiPark': True}}, pdone)
            assert pdone.wait(5) and wait_done(rzp)[-1]['status'] == 'completed'
            zp1_omit = [*zp0, {'role': 'model', 'parts': [{'functionCall': {'id': 'call_zero_1', 'name': 'ZeroArg'}}]},
                        {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_zero_1', 'name': 'ZeroArg', 'response': {'result': 'ok'}}}]}]
            rzp_resume = submit(zp1_omit, sess_omit_park, tools_raw=None)
            assert wait_done(rzp_resume)[-1]['status'] == 'completed'

            # 5. P1-3：Gemini 隔离工作区停放轮（经 history_fork 落入隔离工作区），前文被中转剥离 ID 并注入绕过占位签名，
            #    当前停放轮保留调用 ID 但剥离未声明参数 -> 按归一化前缀 parked-id-v1 路由准确命中隔离工作区并恢复成功！
            sess_gem = '3' * 64
            gem_prior = [
                {'role': 'user', 'parts': [{'text': 'earlier-gem-turn'}]},
                {'role': 'model', 'parts': [{'functionCall': {'id': 'old_call', 'name': 'ZeroArg', 'args': {}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'id': 'old_call', 'name': 'ZeroArg', 'response': {'result': 'r0'}}}]},
                {'role': 'model', 'parts': [{'text': 'earlier-done'}]},
                {'role': 'user', 'parts': [{'text': 'trigger-zero-gem-park'}]},
            ]
            tool_waiting.clear()
            rg_park = submit(gem_prior, sess_gem, tools_raw=edit_tools_raw, messages_history=False, tui_history_fork=True)
            assert tool_waiting.wait(5)
            gpfid = str(uuid4()); gpdone = Event()
            owner.finish_tools({'request_id': gpfid, 'previous_request_id': rg_park, 'api_token_id': 5, 'body': {'tuiPark': True}}, gpdone)
            assert gpdone.wait(5) and wait_done(rg_park)[-1]['status'] == 'completed'
            gem_scope = supervisor.hashlib.sha256(
                supervisor.json.dumps([19, '3' * 32, 1, 5, sess_gem]).encode()
            ).hexdigest()
            forked_gem_scope = supervisor._digest([gem_scope, rg_park])
            # 模拟中转剥离先前历史工具调用的 ID 并注入 Gemini 绕过占位签名，同时当前停放轮保留调用 ID 但省略整个 args。
            relayed_prior = [
                {'role': 'user', 'parts': [{'text': 'earlier-gem-turn'}]},
                {'role': 'model', 'parts': [{'functionCall': {'name': 'ZeroArg', 'args': {}}, 'thoughtSignature': 'skip_thought_signature_validator'}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'ZeroArg', 'response': {'result': 'r0'}}}]},
                {'role': 'model', 'parts': [{'text': 'earlier-done'}]},
                {'role': 'user', 'parts': [{'text': 'trigger-zero-gem-park'}]},
            ]
            relayed_gem_backfill = [
                *relayed_prior,
                {'role': 'model', 'parts': [{'functionCall': {'id': 'call_zero_1', 'name': 'ZeroArg'}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_zero_1', 'name': 'ZeroArg', 'response': {'result': 'ok'}}}]},
            ]
            assert owner._history_workspace(gem_scope, relayed_gem_backfill, messages=False, model='gemini-4-neon-high') == forked_gem_scope
            rg_resume = submit(relayed_gem_backfill, sess_gem, tools_raw=None, messages_history=False)
            assert wait_done(rg_resume)[-1]['status'] == 'completed'
            assert supervisor.read_private(owner.sessions / forked_gem_scope / 'session.json')['phase'] == 'ready'
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-I', '-c', program, str(candidate), str(artifact.REPO / 'services/orchestrator')],
                       check=True, timeout=60)

    def test_tui_supervisor_bash_cd_prefix_strip_hot_and_parked_and_followup(self) -> None:
        """在真实 TuiSupervisor 状态机内验证 Bash 单段合法 `cd <dir> && ` 剥离：
        工具等待事件声明 native_tui_tool_bash_cd_strip=True；客户端回传剥离前缀的 Bash.command 在热续轮与
        停放冷恢复双路径均通过校验，且 visible_history 保留客户端表示使后续轮次零 agy_tui_history_mismatch；
        同时严格拦截非 Bash 工具、元字符注入、命令主体篡改与无 ID 批次。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt
from agy_runtime import tui_supervisor as supervisor

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'

bash_schema = {'properties': ['command', 'description', 'timeout'], 'required': ['command']}
# 1. 单元测试 _bash_cd_prefix_stripped 与 _client_args_match 正反矩阵
assert supervisor._client_args_match(
    {'command': 'rg -n foo src/', 'description': 'search'},
    {'command': 'cd /home/mudssky/projects/dev-workspace && rg -n foo src/', 'description': 'search'},
    bash_schema, tool_name='Bash',
)
assert supervisor._client_args_match(
    {'command': 'npm test'},
    {'command': "cd '/home/my user/work dir'  &&  npm test"},
    bash_schema, tool_name='Bash',
)
assert supervisor._client_args_match(
    {'command': 'pwd'},
    {'command': 'cd "/home/user/项目目录" && pwd'},
    bash_schema, tool_name='Bash',
)
assert supervisor._client_args_match(
    {'command': 'cargo check'},
    {'command': 'cd . && cargo check'},
    bash_schema, tool_name='Bash',
)
assert supervisor._client_args_match(
    {'command': 'ls -la'},
    {'command': 'cd ./ && ls -la'},
    bash_schema, tool_name='Bash',
)
assert supervisor._client_args_match(
    {'command': 'git status'},
    {'command': 'cd C:/work/repo && git status'},
    bash_schema, tool_name='Bash',
)
assert supervisor._client_args_match(
    {'command': 'git status'},
    {'command': "cd 'C:\\work\\my repo' && git status"},
    bash_schema, tool_name='Bash',
)
# 缺失 Bash 白名单条目时退回严格比较，与网关 schema.is_some() 保持一致。
assert not supervisor._client_args_match(
    {'command': 'echo hi'},
    {'command': 'cd /work && echo hi'},
    None, tool_name='Bash',
)
for bad_tool, bad_act, bad_exp in [
    ('CustomTool', 'echo hi', 'cd /work && echo hi'),
    (None, 'echo hi', 'cd /work && echo hi'),
    ('Bash', 'echo b', 'cd /work && echo a'),
    ('Bash', 'echo hi', 'cd /a && cd /b && echo hi'),
    ('Bash', 'npm test', 'cd packages/api && npm test'),
    ('Bash', 'npm test', 'cd ./packages/api && npm test'),
    ('Bash', 'npm test', 'cd .. && npm test'),
    ('Bash', 'npm test', 'cd /repo/../other && npm test'),
    ('Bash', 'npm test', "cd 'C:\\repo\\..\\other' && npm test"),
    ('Bash', 'npm test', 'cd ~/project && npm test'),
    ('Bash', 'echo hi', "cd '/work\tdir' && echo hi"),
    ('Bash', 'echo hi', 'cd /tmp;evil && echo hi'),
    ('Bash', 'echo hi', 'cd $(id) && echo hi'),
    ('Bash', 'echo hi', 'cd "$HOME/work" && echo hi'),
    ('Bash', 'echo hi', 'cd - && echo hi'),
    ('Bash', 'echo hi', 'cd //server/share && echo hi'),
    ('Bash', '', 'cd /work && echo hi'),
]:
    assert not supervisor._client_args_match(
        {'command': bad_act}, {'command': bad_exp}, bash_schema, tool_name=bad_tool,
    ), f'expected reject for {(bad_tool, bad_act, bad_exp)}'

# 2. 真实 TuiSupervisor 状态机端到端验证：能力位下发 + 负测拦截 + 热续轮 + 下一轮同进程前缀续聊 + 停放冷恢复
bash_tools_raw = [{'functionDeclarations': [{
    'name': 'Bash',
    'description': '运行命令',
    'parametersJsonSchema': {
        'type': 'object',
        'properties': {'command': {'type': 'string'}, 'description': {'type': 'string'}},
        'required': ['command'],
        'additionalProperties': False,
    },
}]}]

created_actors = []
events = []
tool_waiting = Event()

def capture(event):
    events.append(event)
    if event.get('event', {}).get('native_tool_pending'):
        tool_waiting.set()

class FakeConversation:
    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, extra_tools=None,
                 native_history=None, system='', compact='', relay=None, history=None):
        self.folder = folder
        self.home = folder / 'home'
        self.tools = list(tools or [])
        self.caller = SimpleNamespace(batch=None) if self.tools else None
        self.after_planner = None
        self.can_add_tools = False
        self.page_reader = None
        self.inherit_mcp = bool(self.tools)
        self.compact = compact
        self.native_history = native_history
        self.resume = previous['session'] if previous else str(uuid4())
        self.step = previous['step'] if previous else -1
        self.worker_id = str(uuid4())
        self.closed = False
        self.last_text = ''
        created_actors.append(self)

    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True

    def ask(self, prompt, until, cancelled, *, before_write=None, **options):
        if before_write:
            before_write()
        self.step += 2
        db_path = self.home / '.gemini/antigravity-cli/conversations' / f'{self.resume}.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not db_path.exists():
            db_path.write_bytes(b'sqlite-fixture')
        if prompt.startswith('trigger-bash-hot'):
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{
                        'id': 'call_bash_hot',
                        'name': 'Bash',
                        'args': {
                            'command': 'cd /home/mudssky/projects/dev-workspace && rg -n foo src/',
                            'description': 'search',
                        },
                    }]}
        if prompt.startswith('trigger-bash-park'):
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{
                        'id': 'call_bash_park',
                        'name': 'Bash',
                        'args': {
                            'command': 'cd /home/mudssky/.worktrees/melo-lyrics-custom-fonts && git status',
                            'description': 'status',
                        },
                    }]}
        self.last_text = 'ok:' + prompt[:24]
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': self.last_text, 'usage': {}}

    def resume_tools(self, results, until, cancelled, *, on_delivered=None, **options):
        if on_delivered:
            on_delivered()
        self.step += 2
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': 'bash-done', 'usage': {}}

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 19, 'environment_id': '4' * 32, 'environment_generation': 1}
    now = time.time_ns() // 1_000_000
    config = {**binding, 'source_sha256': interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 2}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(interactive, 'Conversation', FakeConversation)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(contents, session, *, tools_raw=bash_tools_raw, **fields):
            req = str(uuid4())
            body = {'contents': contents, **({'tools': tools_raw} if tools_raw is not None else {})}
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': req,
                'client_session': session, 'messages_history': True, 'api_token_id': 5,
                'credential_snapshot': {'account_id': 19, 'credential_generation': 1, 'access_token': 'tok',
                    'expires_at': now + 60000, 'email': 'u@example.invalid'},
                'model': 'gemini-4-neon-high', 'native_model': 'MODEL_PLACEHOLDER_M325',
                'deadline_unix_ms': now + 15000, 'body': body,
                'system_prompt_policy': system_prompt.default_policy(), **fields})
            return req

        def wait_done(req):
            deadline_at = time.monotonic() + 5
            while time.monotonic() < deadline_at:
                matched = [e for e in events if e.get('request_id') == req]
                if any(e.get('type') in ('job_finalized', 'rejected') for e in matched):
                    return matched
                time.sleep(0.01)
            raise AssertionError(f'request {req} did not finalize')

        def finish_tools(prev_req, contents):
            fid = str(uuid4())
            done = Event()
            owner.finish_tools({'request_id': fid, 'previous_request_id': prev_req, 'api_token_id': 5,
                                'body': {'contents': contents, 'tools': bash_tools_raw}}, done)
            assert done.wait(5)
            return [e for e in events if e.get('request_id') == fid][-1]

        try:
            # A) 热续轮：验证 native_tui_tool_bash_cd_strip=True、负测拦截、合法 cd 前缀剥离放行及下一轮同进程复用
            sess_hot = 'a' * 64
            h0 = [{'role': 'user', 'parts': [{'text': 'trigger-bash-hot'}]}]
            tool_waiting.clear()
            r1 = submit(h0, sess_hot)
            assert tool_waiting.wait(5)
            wait_evt = [e['event'] for e in events if e.get('request_id') == r1 and e.get('event', {}).get('native_tool_pending')][-1]
            assert wait_evt.get('native_tui_tool_bash_cd_strip') is True

            # 篡改命令主体 -> 必须拒绝 gemini_pending_call_mismatch
            bad_cmd = [*h0,
                       {'role': 'model', 'parts': [{'functionCall': {'id': 'call_bash_hot', 'name': 'Bash', 'args': {
                           'command': 'rg -n bar src/', 'description': 'search',
                       }}}]},
                       {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_bash_hot', 'name': 'Bash', 'response': {'result': 'ok'}}}]}]
            assert finish_tools(r1, bad_cmd)['code'] == 'gemini_pending_call_mismatch'

            # 无 ID 批次剥离 cd 前缀 -> 必须拒绝
            noid_cmd = [*h0,
                        {'role': 'model', 'parts': [{'functionCall': {'name': 'Bash', 'args': {
                            'command': 'rg -n foo src/', 'description': 'search',
                        }}}]},
                        {'role': 'user', 'parts': [{'functionResponse': {'name': 'Bash', 'response': {'result': 'ok'}}}]}]
            assert finish_tools(r1, noid_cmd)['code'] == 'gemini_pending_call_mismatch'

            # 合法剥离单段 cd <cwd> && 前缀 -> 放行热续，且下一轮携带精简历史仍命中同一热进程
            h1_stripped = [*h0,
                           {'role': 'model', 'parts': [{'functionCall': {'id': 'call_bash_hot', 'name': 'Bash', 'args': {
                               'command': 'rg -n foo src/', 'description': 'search',
                           }}}]},
                           {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_bash_hot', 'name': 'Bash', 'response': {'result': 'hit'}}}]}]
            assert finish_tools(r1, h1_stripped)['type'] == 'tools_finished'
            r1_follow = submit(h1_stripped, sess_hot, tools_raw=None,
                               previous_tool_attempt=r1, previous_tool_revision=owner.revision)
            assert wait_done(r1_follow)[-1]['status'] == 'completed'
            assert len(created_actors) == 1

            h2 = [*h1_stripped, {'role': 'model', 'parts': [{'text': 'bash-done'}]},
                  {'role': 'user', 'parts': [{'text': 'continue-after-bash'}]}]
            r2 = submit(h2, sess_hot)
            assert wait_done(r2)[-1]['status'] == 'completed'
            assert len(created_actors) == 1, f'预期第 2 轮复用同一热进程，实际启动了 {len(created_actors)} 个'

            # B) 停放检查点原生冷恢复：注入真实 restart 坐标并验证 checkpoint_resume='parked_tool'、
            #    原会话身份延续、负测拦截及恢复后下一轮继续复用同进程
            sess_park = 'b' * 64
            p0 = [{'role': 'user', 'parts': [{'text': 'trigger-bash-park'}]}]
            tool_waiting.clear()
            rp1 = submit(p0, sess_park)
            assert tool_waiting.wait(5)
            park_actor = created_actors[-1]
            orig_park_session = park_actor.resume
            park_actor.after_planner = park_actor.step
            park_actor.caller.batch = {
                'session': park_actor.resume,
                'step': park_actor.step,
                'results': None,
                'planner_sha256': '2' * 64,
                'calls': [{
                    'id': 'call_bash_park',
                    'name': 'Bash',
                    'args': {
                        'command': 'cd /home/mudssky/.worktrees/melo-lyrics-custom-fonts && git status',
                        'description': 'status',
                    },
                }],
            }
            pfid = str(uuid4()); pdone = Event()
            owner.finish_tools({'request_id': pfid, 'previous_request_id': rp1, 'api_token_id': 5, 'body': {'tuiPark': True}}, pdone)
            assert pdone.wait(5) and wait_done(rp1)[-1]['status'] == 'completed'
            park_scope = supervisor.hashlib.sha256(
                supervisor.json.dumps([19, '4' * 32, 1, 5, sess_park]).encode()
            ).hexdigest()
            parked_cp = supervisor.read_private(owner.sessions / park_scope / 'session.json')
            assert 'parked_tool' in parked_cp and 'restart' in parked_cp, parked_cp

            # 停放恢复负测：篡改命令主体必须拒绝且不得消费停放检查点
            p1_bad = [*p0,
                      {'role': 'model', 'parts': [{'functionCall': {'id': 'call_bash_park', 'name': 'Bash', 'args': {
                          'command': 'git diff', 'description': 'status',
                      }}}]},
                      {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_bash_park', 'name': 'Bash', 'response': {'result': 'clean'}}}]}]
            try:
                submit(p1_bad, sess_park)
                raise AssertionError('停放恢复篡改命令主体必须拒绝')
            except supervisor.InputError as err:
                assert str(err) == 'gemini_pending_call_mismatch', str(err)

            p1_stripped = [*p0,
                           {'role': 'model', 'parts': [{'functionCall': {'id': 'call_bash_park', 'name': 'Bash', 'args': {
                               'command': 'git status', 'description': 'status',
                           }}}]},
                           {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_bash_park', 'name': 'Bash', 'response': {'result': 'clean'}}}]}]
            def fake_resume_copy(source, destination, session_id, step, tail, planner_sha, **kw):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b'resumed-db')
                return step + len(tail)
            with patch.object(supervisor.tui_native_history, 'resume_copy', side_effect=fake_resume_copy):
                rp_resume = submit(p1_stripped, sess_park)
                rp_resume_evts = wait_done(rp_resume)
            assert rp_resume_evts[-1]['status'] == 'completed', rp_resume_evts
            assert rp_resume_evts[-1].get('tui_diagnostic', {}).get('checkpoint_resume') == 'parked_tool', rp_resume_evts[-1]
            resumed_actor = created_actors[-1]
            assert resumed_actor.native_history is None
            assert resumed_actor.resume == orig_park_session
            assert supervisor.read_private(owner.sessions / park_scope / 'session.json')['phase'] == 'ready'

            # 停放原生恢复后的下一轮携带剥离后的精简历史，仍命中同一恢复进程（不重导）
            actors_before_follow = len(created_actors)
            p2_follow = [*p1_stripped,
                         {'role': 'model', 'parts': [{'text': resumed_actor.last_text}]},
                         {'role': 'user', 'parts': [{'text': 'after-parked-bash'}]}]
            rp_follow = submit(p2_follow, sess_park)
            assert wait_done(rp_follow)[-1]['status'] == 'completed'
            assert len(created_actors) == actors_before_follow, '预期停放恢复后下一轮复用同一热进程'
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-I', '-c', program, str(candidate), str(artifact.REPO / 'services/orchestrator')],
                       check=True, timeout=60)

    def test_tui_supervisor_no_tools_history_isolation_and_bidirectional_guards(self) -> None:
        """在真实 TuiSupervisor 状态机内验证 Bug #2：inherit_mcp=True 主会话下未识别的无工具带历史侧路切至隔离无工具工作区、
        主带工具下一轮零 agy_tui_history_mismatch 热命中、无工具子流续轮热命中、同分叉点多笔异文无工具侧路互不碰撞，
        以及正向/反向在途同文互斥、跨工作区防重（cancelled/active）与主停放检查点不可绕过。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt
from agy_runtime import tui_supervisor as supervisor

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'

tools_raw = [{'functionDeclarations': [{
    'name': 'Read',
    'description': '读取文件',
    'parametersJsonSchema': {'type': 'object', 'properties': {'path': {'type': 'string'}}, 'required': ['path']},
}]}]

created_actors = []
events = []
block_started = Event()
block_release = Event()
tool_waiting = Event()

def capture(event):
    events.append(event)
    if event.get('event', {}).get('native_tool_pending'):
        tool_waiting.set()

class FakeConversation:
    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, extra_tools=None,
                 native_history=None, system='', compact='', relay=None, history=None):
        self.folder = folder
        self.home = folder / 'home'
        self.tools = list(tools or [])
        self.caller = object() if self.tools else None
        self.can_add_tools = False
        self.page_reader = None
        self.inherit_mcp = bool(self.tools)
        self.compact = compact
        self.native_history = native_history
        self.resume = previous['session'] if previous else str(uuid4())
        self.step = previous['step'] if previous else -1
        self.worker_id = str(uuid4())
        self.model = model
        self.closed = False
        self.ask_prompts = []
        created_actors.append(self)

    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True

    def ask(self, prompt, until, cancelled, *, before_write=None, **options):
        if before_write:
            before_write()
        self.ask_prompts.append(prompt)
        if prompt.startswith('fail-after-write:'):
            raise supervisor.InputError('agy_tui_execution_failed')
        if prompt.startswith('hold:'):
            block_started.set()
            assert block_release.wait(5)
        self.step += 2
        db_path = self.home / '.gemini/antigravity-cli/conversations' / f'{self.resume}.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not db_path.exists():
            db_path.write_bytes(b'sqlite-fixture')
        reply = 'reply:' + prompt
        transcript = self.home / interactive.TRANSCRIPT / self.resume / '.system_generated/logs/transcript_full.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        with transcript.open('a', encoding='utf-8') as stream:
            stream.write(supervisor.json.dumps({
                'step_index': self.step - 1, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                'content': '<USER_REQUEST>\n' + prompt + '\n</USER_REQUEST>\n',
            }) + '\n')
            if not prompt.startswith('park-tool:'):
                stream.write(supervisor.json.dumps({
                    'step_index': self.step, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                    'model': self.model, 'content': reply,
                }) + '\n')
        if prompt.startswith('park-tool:'):
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{'id': 'call_p1', 'name': 'Read', 'args': {'path': 'a.txt'}}]}
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': reply, 'usage': {}}

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 19, 'environment_id': '4' * 32, 'environment_generation': 1}
    now = time.time_ns() // 1_000_000
    config = {**binding, 'source_sha256': interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 4}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(interactive, 'Conversation', FakeConversation)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(contents, session, *, tools=None, **fields):
            req = str(uuid4())
            body = {'contents': contents, **({'tools': tools} if tools is not None else {})}
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': req,
                'client_session': session, 'messages_history': True, 'api_token_id': 5,
                'credential_snapshot': {'account_id': 19, 'credential_generation': 1, 'access_token': 'tok',
                    'expires_at': now + 60000, 'email': 'u@example.invalid'},
                'model': 'gemini-4-neon-high', 'native_model': 'MODEL_PLACEHOLDER_M325',
                'deadline_unix_ms': now + 15000, 'body': body,
                'system_prompt_policy': system_prompt.default_policy(), **fields})
            return req

        def wait_done(req):
            deadline_at = time.monotonic() + 5
            while time.monotonic() < deadline_at:
                matched = [e for e in events if e.get('request_id') == req]
                if any(e.get('type') in ('job_finalized', 'rejected') for e in matched):
                    return matched
                time.sleep(0.01)
            raise AssertionError(f'request {req} did not finalize')

        def assert_completed(req):
            evts = wait_done(req)
            assert evts[-1].get('status') == 'completed', evts
            return evts

        try:
            sess = 'f' * 64
            main_scope = supervisor.hashlib.sha256(
                supervisor.json.dumps([19, '4' * 32, 1, 5, sess]).encode()
            ).hexdigest()

            # 1. 主带工具 Turn 1 落地 main_scope (inherit_mcp=True)。
            h0 = [{'role': 'user', 'parts': [{'text': 'main-turn-1'}]}]
            r_m1 = submit(h0, sess, tools=tools_raw)
            assert_completed(r_m1)
            main_actor = created_actors[-1]
            h1 = [*h0, {'role': 'model', 'parts': [{'text': 'reply:main-turn-1'}]}]
            h1_key = supervisor._history_key(h1)
            cp_main_1 = supervisor.read_private(owner.sessions / main_scope / 'session.json')
            assert cp_main_1['inherit_mcp'] is True and cp_main_1['history_key'] == h1_key

            # 2. 未识别的无工具带历史侧路 Turn A1 到达 -> 自动迁入隔离 no_tools_scope，主工作区检查点零污染！
            c_a1 = [*h1, {'role': 'user', 'parts': [{'text': 'side-unrecognized-A1'}]}]
            r_a1 = submit(c_a1, sess, tools=None)
            assert_completed(r_a1)
            side_actor_a = created_actors[-1]
            assert side_actor_a is not main_actor and side_actor_a.inherit_mcp is False
            cp_main_after_a1 = supervisor.read_private(owner.sessions / main_scope / 'session.json')
            assert cp_main_after_a1['history_key'] == h1_key and cp_main_after_a1['inherit_mcp'] is True

            # 3. 主带工具 Turn 2 继续对话 -> 直接热命中原 main_actor，零 agy_tui_history_mismatch！
            c_m2 = [*h1, {'role': 'user', 'parts': [{'text': 'main-turn-2'}]}]
            r_m2 = submit(c_m2, sess, tools=tools_raw)
            assert_completed(r_m2)
            assert main_actor.ask_prompts == ['main-turn-1', 'main-turn-2']
            assert len(created_actors) == 2
            h2 = [*c_m2, {'role': 'model', 'parts': [{'text': 'reply:main-turn-2'}]}]

            # 4. 无工具子流 Turn A2 沿 history-workspaces 回接原 side_actor_a 热复用缓存！
            h_a1 = [*c_a1, {'role': 'model', 'parts': [{'text': 'reply:side-unrecognized-A1'}]}]
            c_a2 = [*h_a1, {'role': 'user', 'parts': [{'text': 'side-unrecognized-A2'}]}]
            r_a2 = submit(c_a2, sess, tools=None)
            assert wait_done(r_a2)[-1]['status'] == 'completed'
            assert side_actor_a.ask_prompts == ['side-unrecognized-A1', 'side-unrecognized-A2']
            assert len(created_actors) == 2

            # 5. 同分叉点 H1 到达第二笔异文无工具侧路 Turn A1' -> 独立隔离工作区，不与 A1 冲突！
            c_a1_b = [*h1, {'role': 'user', 'parts': [{'text': 'side-unrecognized-A1-distinct'}]}]
            r_a1_b = submit(c_a1_b, sess, tools=None)
            assert wait_done(r_a1_b)[-1]['status'] == 'completed'
            assert len(created_actors) == 3

            # 6. 主历史推进至 H2 后，主工作区在途阻塞期间：
            #    (a) 同文无工具重试被双向在途互斥拦截 (agy_tui_session_busy，不发 distinct_text_history 防双发)；
            #    (b) 异文无工具带历史遵循既有 agy_tui_distinct_text_history 契约交由网关走隔离 history_fork！
            block_started.clear(); block_release.clear()
            c_m3 = [*h2, {'role': 'user', 'parts': [{'text': 'hold:main-turn-3'}]}]
            r_m3 = submit(c_m3, sess, tools=tools_raw)
            assert block_started.wait(5)
            try:
                submit(c_m3, sess, tools=None)
                raise AssertionError('主带工具在途时同文无工具重试必须返回 agy_tui_session_busy')
            except supervisor.InputError as err:
                assert str(err) == 'agy_tui_session_busy' and err.diagnostic_code is None, (str(err), err.diagnostic_code)
            c_b1 = [*h2, {'role': 'user', 'parts': [{'text': 'side-concurrent-B1'}]}]
            try:
                submit(c_b1, sess, tools=None)
                raise AssertionError('主带工具在途时异文带历史应返回 agy_tui_distinct_text_history 供网关分叉')
            except supervisor.InputError as err:
                assert str(err) == 'agy_tui_session_busy' and err.diagnostic_code == 'agy_tui_distinct_text_history', (
                    str(err), err.diagnostic_code
                )
            block_release.set()
            assert_completed(r_m3)
            assert main_actor.ask_prompts == ['main-turn-1', 'main-turn-2', 'hold:main-turn-3']
            h3 = [*c_m3, {'role': 'model', 'parts': [{'text': 'reply:hold:main-turn-3'}]}]

            # 7. P0-1 反向在途双发防护：无工具带历史先在隔离工作区在途阻塞，
            #    (a) 同文带工具重试必须被拦截；(b) 异文主带工具轮仍可并行执行主工作区零阻塞！
            block_started.clear(); block_release.clear()
            c_rev = [*h3, {'role': 'user', 'parts': [{'text': 'hold:reverse-retry'}]}]
            r_rev_nt = submit(c_rev, sess, tools=None)
            assert block_started.wait(5)
            try:
                submit(c_rev, sess, tools=tools_raw)
                raise AssertionError('无工具先到在途时同文带工具重试必须被拦截防止双发')
            except supervisor.InputError as err:
                assert str(err) == 'agy_tui_session_busy' and err.diagnostic_code is None, (str(err), err.diagnostic_code)
            c_m4 = [*h3, {'role': 'user', 'parts': [{'text': 'main-turn-4-parallel'}]}]
            r_m4 = submit(c_m4, sess, tools=tools_raw)
            assert_completed(r_m4)
            assert main_actor.ask_prompts == ['main-turn-1', 'main-turn-2', 'hold:main-turn-3', 'main-turn-4-parallel']
            block_release.set()
            assert_completed(r_rev_nt)
            h4 = [*c_m4, {'role': 'model', 'parts': [{'text': 'reply:main-turn-4-parallel'}]}]

            # 8. P0-1 / P2-1 真实写入后异常收口 + 增量重试（带工具与无工具）反向防重：
            #    无工具带历史在 no_tools_scope 写入后真实失败落盘未决回执，随后带工具完整重试、带工具增量重试与无工具增量重试
            #    均必须拦截，且全部 actor 物理提交总数绝不增加！
            c_fail = [*h4, {'role': 'user', 'parts': [{'text': 'fail-after-write:real-crash'}]}]
            r_fail = submit(c_fail, sess, tools=None)
            fail_evts = wait_done(r_fail)
            assert fail_evts[-1].get('status') == 'error', fail_evts
            total_asks_after_fail = sum(len(actor.ask_prompts) for actor in created_actors)
            for retry_label, retry_contents, retry_tools in (
                ('完整带历史带工具重试', c_fail, tools_raw),
                ('无历史增量带工具重试', [{'role': 'user', 'parts': [{'text': 'fail-after-write:real-crash'}]}], tools_raw),
                ('无历史增量无工具重试', [{'role': 'user', 'parts': [{'text': 'fail-after-write:real-crash'}]}], None),
            ):
                try:
                    submit(retry_contents, sess, tools=retry_tools)
                    raise AssertionError(f'{retry_label}必须命中隔离无工具工作区未决状态拦截')
                except supervisor.InputError as err:
                    assert str(err) == 'agy_tui_session_uncertain', (retry_label, str(err))
            assert sum(len(actor.ask_prompts) for actor in created_actors) == total_asks_after_fail

            # 8b. 反向落盘防重：cancelled / crashed active / timed_out_input 同样在完整重试与增量重试下全部拦截。
            c_cancel = [*h4, {'role': 'user', 'parts': [{'text': 'reverse-cancelled-input'}]}]
            cancel_full = supervisor._history_key(c_cancel)
            cancel_scope = supervisor._digest([main_scope, 'no_tools', 'gemini-4-neon-high', cancel_full])
            cancel_prompt_sha = supervisor.hashlib.sha256(b'reverse-cancelled-input').hexdigest()
            cancel_dir = supervisor.private_dir(owner.sessions / cancel_scope / 'cancelled')
            supervisor.atomic_json(cancel_dir / (cancel_prompt_sha + '.json'), {'request_id': str(uuid4())})
            for retry_contents in (c_cancel, [{'role': 'user', 'parts': [{'text': 'reverse-cancelled-input'}]}]):
                try:
                    submit(retry_contents, sess, tools=tools_raw)
                    raise AssertionError('隔离无工具工作区已取消的同文请求切回带工具重试必须拦截')
                except supervisor.InputError as err:
                    assert str(err) == 'agy_tui_turn_cancelled', str(err)

            c_crash = [*h4, {'role': 'user', 'parts': [{'text': 'reverse-crashed-active'}]}]
            crash_full = supervisor._history_key(c_crash)
            crash_scope = supervisor._digest([main_scope, 'no_tools', 'gemini-4-neon-high', crash_full])
            crash_prompt_sha = supervisor.hashlib.sha256(b'reverse-crashed-active').hexdigest()
            crash_dir = supervisor.private_dir(owner.sessions / crash_scope)
            supervisor.atomic_json(crash_dir / 'session.json', {
                'phase': 'active', 'model': 'gemini-4-neon-high', 'kernel': supervisor.BUILTIN,
                'request_id': str(uuid4()), 'prompt_sha256': crash_prompt_sha,
            })
            for retry_contents in (c_crash, [{'role': 'user', 'parts': [{'text': 'reverse-crashed-active'}]}]):
                try:
                    submit(retry_contents, sess, tools=tools_raw)
                    raise AssertionError('隔离无工具工作区崩溃遗留 active 的同文请求切回带工具重试必须拦截')
                except supervisor.InputError as err:
                    assert str(err) == 'agy_tui_session_uncertain', str(err)

            c_timeout = [*h4, {'role': 'user', 'parts': [{'text': 'reverse-timed-out-input'}]}]
            to_full = supervisor._history_key(c_timeout)
            to_scope = supervisor._digest([main_scope, 'no_tools', 'gemini-4-neon-high', to_full])
            to_dir = supervisor.private_dir(owner.sessions / to_scope)
            supervisor.atomic_json(to_dir / 'session.json', {
                'phase': 'empty', 'model': 'gemini-4-neon-high', 'kernel': supervisor.BUILTIN,
                'stop_history_key': supervisor._history_key(h4),
                'timed_out_input': {'key': supervisor._history_key(c_timeout[-1:])},
            })
            for retry_contents in (c_timeout, [{'role': 'user', 'parts': [{'text': 'reverse-timed-out-input'}]}]):
                try:
                    submit(retry_contents, sess, tools=tools_raw)
                    raise AssertionError('隔离无工具工作区留存 timed_out_input 的同文请求切回带工具重试必须拦截')
                except supervisor.InputError as err:
                    assert str(err) == 'agy_tui_session_uncertain', str(err)

            # 8c. P1-2：主工作区文本超时恢复后启用 history_prompt_key 且留有旧短正文与 recovery- 回执，
            #     客户端携带推进后的已确认前缀 h4 再发字面相同的无工具「继续」必须放行迁入隔离工作区！
            main_cp_path = owner.sessions / main_scope / 'session.json'
            main_cp_hpk = supervisor.read_private(main_cp_path)
            main_cp_hpk['history_prompt_key'] = True
            supervisor.atomic_json(main_cp_path, main_cp_hpk)
            cont_turn = {'role': 'user', 'parts': [{'text': '继续'}]}
            cont_sha = supervisor.hashlib.sha256('继续'.encode()).hexdigest()
            cont_plain = supervisor._history_key([cont_turn])
            unres_dir = supervisor.private_dir(owner.sessions / main_scope / 'unresolved')
            supervisor.atomic_json(unres_dir / (cont_sha + '.json'), {'request_id': str(uuid4())})
            supervisor.atomic_json(unres_dir / ('recovery-' + cont_plain + '.json'), {'request_id': str(uuid4())})
            r_cont_nt = submit([*h4, cont_turn], sess, tools=None)
            assert_completed(r_cont_nt)
            # 清理人工写入的旧恢复回执标记，保持后续步骤干净。
            (unres_dir / (cont_sha + '.json')).unlink(missing_ok=True)
            (unres_dir / ('recovery-' + cont_plain + '.json')).unlink(missing_ok=True)

            # 9. 主工作区存在 parked_tool 时，无工具带历史侧路不可绕过停放检查点约束！
            tool_waiting.clear()
            c_park = [*h4, {'role': 'user', 'parts': [{'text': 'park-tool:main'}]}]
            r_park = submit(c_park, sess, tools=tools_raw)
            assert tool_waiting.wait(5)
            pfid = str(uuid4())
            pdone = Event()
            owner.finish_tools({'request_id': pfid, 'previous_request_id': r_park, 'api_token_id': 5,
                                'body': {'tuiPark': True}}, pdone)
            assert pdone.wait(5)
            assert_completed(r_park)
            try:
                submit([*h4, {'role': 'user', 'parts': [{'text': 'bypass-parked-attempt'}]}], sess, tools=None)
                raise AssertionError('主工作区处于 parked_tool 时无工具带历史请求不得绕过原约束')
            except supervisor.InputError as err:
                assert str(err) in ('gemini_pending_history_mismatch', 'agy_tui_history_mismatch'), str(err)
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-I', '-c', program, str(candidate), str(artifact.REPO / 'services/orchestrator')],
                       check=True, timeout=60)

    def test_gemini_tool_turn_tolerates_relay_model_text_and_preserves_cache_across_turns(self) -> None:
        """验证 Gemini 入口（messages_history=False）下 Responses→Gemini 中转剥离/裁剪/重排工具轮前导纯文本时：
        热续轮、主动停放（tuiPark）恢复、旧内核停放兼容与热工具循环结束后的无 ID 新用户提问均保持同进程/同库复用，
        同时覆盖 Messages 严格口径、原轮与历史裸工具轮禁注伪文本、非纯文本脏分片、参数/签名/纯文本轮篡改、
        等价历史取消防重（P0-1）及增量 [Q] 检查点前文完整延续（P1-1）。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path[:0] = sys.argv[1:]
from agy_runtime import interactive, system_prompt
from agy_runtime import tui_supervisor as supervisor

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'

tools_raw = [{'functionDeclarations': [{
    'name': 'Read',
    'description': '读取文件',
    'parametersJsonSchema': {'type': 'object', 'properties': {'path': {'type': 'string'}}, 'required': ['path']},
}]}]

created_actors = []
events = []
tool_waiting = Event()
cancel_entered = Event()

def capture(event):
    events.append(event)
    if event.get('event', {}).get('native_tool_pending'):
        tool_waiting.set()

class FakeConversation:
    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, extra_tools=None,
                 native_history=None, system='', compact='', relay=None, history=None):
        self.folder = folder
        self.home = folder / 'home'
        self.tools = list(tools or [])
        self.caller = SimpleNamespace(batch=None) if self.tools else None
        self.can_add_tools = False
        self.page_reader = None
        self.inherit_mcp = bool(self.tools)
        self.after_planner = None
        self.compact = compact
        self.native_history = native_history
        self.resume = previous['session'] if previous else str(uuid4())
        self.step = previous['step'] if previous else -1
        self.worker_id = str(uuid4())
        self.model = model
        self.closed = False
        self.resume_count = 0
        created_actors.append(self)

    def alive(self):
        return not self.closed

    def close(self):
        self.closed = True

    def _touch_db(self):
        db_path = self.home / '.gemini/antigravity-cli/conversations' / f'{self.resume}.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not db_path.exists():
            db_path.write_bytes(b'sqlite-fixture')

    def ask(self, prompt, until, cancelled, *, before_write=None, project=None, **options):
        if before_write:
            before_write()
        self.step += 2
        self._touch_db()
        if prompt == 'gemini-lead-text':
            if project:
                project(self.resume, self.worker_id, '正在查看文件...')
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '\n', 'usage': {},
                    'calls': [{'id': 'call_g1', 'name': 'Read', 'args': {'path': 'a.txt'}}]}
        if prompt == 'gemini-bare-call':
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{'id': 'call_bare', 'name': 'Read', 'args': {'path': 'bare.txt'}}]}
        if prompt == 'messages-lead-text':
            if project:
                project(self.resume, self.worker_id, 'Messages 前导文案')
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{'id': 'call_m1', 'name': 'Read', 'args': {'path': 'm.txt'}}]}
        if prompt == 'gemini-park-lead-text':
            if project:
                project(self.resume, self.worker_id, '准备停放前导文本')
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{'id': 'call_p1', 'name': 'Read', 'args': {'path': 'p.txt'}}]}
        if prompt == 'gemini-cancel-wait':
            cancel_entered.set()
            assert cancelled.wait(5)
            self.interrupted_step = self.step
            raise supervisor.InputError('request_cancelled')
        if prompt == 'tool-fail-after-deliver':
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '', 'usage': {},
                    'calls': [{'id': 'call_fail_1', 'name': 'Read', 'args': {'path': 'fail.txt'}}]}
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': 'final:' + prompt, 'usage': {}}

    def resume_tools(self, results, until, cancelled, *, on_delivered=None, project=None, **options):
        if on_delivered:
            on_delivered()
        if any(item.get('id') == 'call_fail_1' for item in results):
            raise supervisor.InputError('agy_tui_unverified_answer', diagnostic_code='unverified_empty_output')
        self.resume_count += 1
        self.step += 2
        self._touch_db()
        if self.resume_count == 1:
            if project:
                project(self.resume, self.worker_id, '继续读取第二个文件...')
            return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                    'user_step': self.step - 1, 'text': '\n', 'usage': {},
                    'calls': [{'id': 'call_g2', 'name': 'Read', 'args': {'path': 'b.txt'}}]}
        return {'session': self.resume, 'worker_id': self.worker_id, 'step': self.step,
                'user_step': self.step - 1, 'text': '工具循环完成结论', 'usage': {}}

with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    binding = {'account_id': 27, 'environment_id': '5' * 32, 'environment_generation': 1}
    now = time.time_ns() // 1_000_000
    config = {**binding, 'source_sha256': interactive.SOURCE_SHA, 'memory_mib': 0, 'proxy_url': '',
              'work_root': str(root / 'work'), 'session_root': str(root / 'sessions'),
              'binary_path': str(root / 'synthetic-image'), 'max_workers': 4}
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output') as output,
          patch.object(interactive, 'Conversation', FakeConversation)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(contents, session, *, messages_history=False, tools=tools_raw, **fields):
            req = str(uuid4())
            body = {'contents': contents, **({'tools': tools} if tools is not None else {})}
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': req,
                'client_session': session, 'messages_history': messages_history, 'tui_projection': True, 'api_token_id': 13,
                'credential_snapshot': {'account_id': 27, 'credential_generation': 1, 'access_token': 'tok',
                    'expires_at': now + 60000, 'email': 'u@example.invalid'},
                'model': 'gemini-4-neon-xhigh', 'native_model': 'MODEL_PLACEHOLDER_M535',
                'deadline_unix_ms': now + 15000, 'body': body,
                'system_prompt_policy': system_prompt.default_policy(), **fields})
            return req

        def finish_tools(prev_req, contents):
            fid = str(uuid4())
            done = Event()
            owner.finish_tools({'request_id': fid, 'previous_request_id': prev_req, 'api_token_id': 13,
                                'body': {'contents': contents, 'tools': tools_raw}}, done)
            assert done.wait(5)
            return [e for e in events if e.get('request_id') == fid][-1]

        def wait_done(req):
            deadline_at = time.monotonic() + 5
            while time.monotonic() < deadline_at:
                matched = [e for e in events if e.get('request_id') == req]
                if any(e.get('type') in ('job_finalized', 'rejected') for e in matched):
                    return matched
                time.sleep(0.01)
            raise AssertionError(f'request {req} did not finalize')

        try:
            # 1. Gemini 热续轮全链路：Turn 1 前导文本+调用 -> Turn 2 剥离文本 -> Turn 3 裁剪并重排文本 -> 纯文本收尾
            #    -> Turn 4 经无 ID 中转发起新提问，全程命中同一进程/检查点、零冷导入！
            sess = '1' * 64
            u1 = {'role': 'user', 'parts': [{'text': 'gemini-lead-text'}]}
            tool_waiting.clear()
            r1 = submit([u1], sess, messages_history=False)
            assert tool_waiting.wait(5)
            assert len(created_actors) == 1

            # 负测 1a：夹带 thought=True 脏分片必须拒绝
            bad_thought = [u1, {'role': 'model', 'parts': [
                {'thought': True, 'text': '伪造思考'},
                {'functionCall': {'id': 'call_g1', 'name': 'Read', 'args': {'path': 'a.txt'}}},
            ]}, {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_g1', 'name': 'Read', 'response': {'text': 'ok'}}}]}]
            assert finish_tools(r1, bad_thought)['code'] == 'gemini_pending_call_mismatch'

            # 负测 1b：非绕过伪造 thoughtSignature 必须拒绝
            bad_sig = [u1, {'role': 'model', 'parts': [
                {'functionCall': {'id': 'call_g1', 'name': 'Read', 'args': {'path': 'a.txt'}}, 'thoughtSignature': 'forged_sig'},
            ]}, {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_g1', 'name': 'Read', 'response': {'text': 'ok'}}}]}]
            assert finish_tools(r1, bad_sig)['code'] == 'gemini_pending_call_mismatch'

            # 负测 1c：实参篡改必须拒绝
            bad_args = [u1, {'role': 'model', 'parts': [
                {'functionCall': {'id': 'call_g1', 'name': 'Read', 'args': {'path': 'evil.txt'}}},
            ]}, {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_g1', 'name': 'Read', 'response': {'text': 'ok'}}}]}]
            assert finish_tools(r1, bad_args)['code'] == 'gemini_pending_call_mismatch'

            # 正测 1a：中转彻底剥离前导文本（仅保留 functionCall + 网关补回的 id）-> 热续轮命中同进程！
            m1_stripped = {'role': 'model', 'parts': [{'functionCall': {'id': 'call_g1', 'name': 'Read', 'args': {'path': 'a.txt'}}}]}
            u2_with_id = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_g1', 'name': 'Read', 'response': {'text': 'content-a'}}}]}
            c2 = [u1, m1_stripped, u2_with_id]
            assert finish_tools(r1, c2)['type'] == 'tools_finished'
            tool_waiting.clear()
            r2 = submit(c2, sess, messages_history=False, previous_tool_attempt=r1, previous_tool_revision=owner.revision)
            assert tool_waiting.wait(5)
            assert len(created_actors) == 1

            # 正测 1b：Turn 3 中转把文本裁剪且重排到 functionCall 之后 -> 继续命中同进程并以纯文本收尾！
            m2_reordered = {'role': 'model', 'parts': [
                {'functionCall': {'id': 'call_g2', 'name': 'Read', 'args': {'path': 'b.txt'}}},
                {'text': '继续读取第二个文件'},
            ]}
            u3_with_id = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_g2', 'name': 'Read', 'response': {'text': 'content-b'}}}]}
            c3 = [*c2, m2_reordered, u3_with_id]
            assert finish_tools(r2, c3)['type'] == 'tools_finished'
            r3 = submit(c3, sess, messages_history=False, previous_tool_attempt=r2, previous_tool_revision=owner.revision)
            assert wait_done(r3)[-1].get('status') == 'completed'
            assert len(created_actors) == 1

            # 负测 1d：纯文本模型轮（工具循环结束后的结论）被篡改时仍必须拦截，绝不能误放行！
            tampered_followup = [
                u1,
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'a.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'content-a'}}}]},
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'b.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'content-b'}}}]},
                {'role': 'model', 'parts': [{'text': '被篡改的结论'}]},
                {'role': 'user', 'parts': [{'text': '追问'}]},
            ]
            r_tampered = submit(tampered_followup, sess, messages_history=False)
            rej_tampered = wait_done(r_tampered)[-1]
            assert rej_tampered.get('type') == 'rejected' and rej_tampered.get('code') == 'agy_tui_history_mismatch', rej_tampered

            # 正测 1c：工具循环结束后，无 ID 中转带着剥离 id 与前导文本的完整历史发起新提问 -> 通过 gemini_history_key 复用同一活进程！
            noid_followup = [
                u1,
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'a.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'content-a'}}}]},
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'b.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'content-b'}}}]},
                {'role': 'model', 'parts': [{'text': '工具循环完成结论'}]},
                {'role': 'user', 'parts': [{'text': '新提问延续缓存'}]},
            ]
            r4 = submit(noid_followup, sess, messages_history=False)
            ev4 = wait_done(r4)[-1]
            assert ev4.get('status') == 'completed', ev4
            assert len(created_actors) == 1, '热工具循环结束后无 ID 中转新提问应继续复用同一活进程零冷导入'

            # 正测 1d（P1-2 回归）：Turn 1 原本输出过前导正文（中转在 Turn 2 曾剥离），后续完整历史重新带回原正文仍不得误判为裸调用！
            restored_text_followup = [
                u1,
                {'role': 'model', 'parts': [{'text': '正在查看文件...\n'}, {'functionCall': {'name': 'Read', 'args': {'path': 'a.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'content-a'}}}]},
                {'role': 'model', 'parts': [{'text': '继续读取第二个文件...\n'}, {'functionCall': {'name': 'Read', 'args': {'path': 'b.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'content-b'}}}]},
                {'role': 'model', 'parts': [{'text': '工具循环完成结论'}]},
                {'role': 'user', 'parts': [{'text': '新提问延续缓存'}]},
                {'role': 'model', 'parts': [{'text': 'final:新提问延续缓存'}]},
                {'role': 'user', 'parts': [{'text': '恢复原正文续问'}]},
            ]
            r4b = submit(restored_text_followup, sess, messages_history=False)
            ev4b = wait_done(r4b)[-1]
            assert ev4b.get('status') == 'completed', ev4b
            assert len(created_actors) == 1, '原本有正文的工具轮先被剥离后又恢复正文应继续复用同进程'

            # 2. 负测：原轮无任何前导文本时，Gemini 入口也禁止注入非空伪文本。
            sess_bare = '2' * 64
            u_bare = {'role': 'user', 'parts': [{'text': 'gemini-bare-call'}]}
            tool_waiting.clear()
            rb = submit([u_bare], sess_bare, messages_history=False)
            assert tool_waiting.wait(5)
            fake_text = [u_bare, {'role': 'model', 'parts': [
                {'text': '凭空伪造的文本'},
                {'functionCall': {'id': 'call_bare', 'name': 'Read', 'args': {'path': 'bare.txt'}}},
            ]}, {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_bare', 'name': 'Read', 'response': {'text': 'ok'}}}]}]
            assert finish_tools(rb, fake_text)['code'] == 'gemini_pending_call_mismatch'
            owner.cancel(rb, 13)
            wait_done(rb)

            # 3. 负测：Messages 入口（messages_history=True）保持严格校验，剥离前导文本仍必须拒绝！
            sess_msg = '3' * 64
            u_msg = {'role': 'user', 'parts': [{'text': 'messages-lead-text'}]}
            tool_waiting.clear()
            rm = submit([u_msg], sess_msg, messages_history=True)
            assert tool_waiting.wait(5)
            msg_stripped = [u_msg, {'role': 'model', 'parts': [
                {'functionCall': {'id': 'call_m1', 'name': 'Read', 'args': {'path': 'm.txt'}}},
            ]}, {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_m1', 'name': 'Read', 'response': {'text': 'ok'}}}]}]
            assert finish_tools(rm, msg_stripped)['code'] == 'gemini_pending_call_mismatch'
            owner.cancel(rm, 13)
            wait_done(rm)

            # 4. 正测：Gemini 分叉工作区主动停放（tuiPark）后，无 ID + 占位签名 + 剥离前导文本仍精准命中 parked_tool 恢复！
            sess_park = '4' * 64
            u_p0 = {'role': 'user', 'parts': [{'text': '旧问题'}]}
            m_p0 = {'role': 'model', 'parts': [{'text': '旧回答'}]}
            u_p1 = {'role': 'user', 'parts': [{'text': 'gemini-park-lead-text'}]}
            tool_waiting.clear()
            rp = submit([u_p0, m_p0, u_p1], sess_park, messages_history=False, tui_history_fork=True)
            assert tool_waiting.wait(5)
            parked_actor = created_actors[-1]
            parked_actor.after_planner = parked_actor.step
            parked_actor.caller.batch = {
                'session': parked_actor.resume,
                'step': parked_actor.step,
                'results': None,
                'planner_sha256': '2' * 64,
                'calls': [{'id': 'call_p1', 'name': 'Read', 'args': {'path': 'p.txt'}}],
            }
            pfid = str(uuid4())
            pdone = Event()
            owner.finish_tools({'request_id': pfid, 'previous_request_id': rp, 'api_token_id': 13,
                                'body': {'tuiPark': True}}, pdone)
            assert pdone.wait(5)
            assert wait_done(rp)[-1].get('status') == 'completed'
            parked_backfill = [
                u_p0, m_p0, u_p1,
                {'role': 'model', 'parts': [
                    {'functionCall': {'name': 'Read', 'args': {'path': 'p.txt'}},
                     'thoughtSignature': 'context_engineering_is_the_way_to_go'},
                ]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'parked-ok'}}}]},
            ]
            def fake_resume_copy(source, destination, session_id, step, tail, planner_sha, **kw):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b'resumed-db')
                return step + len(tail)
            with patch.object(supervisor.tui_native_history, 'resume_copy', side_effect=fake_resume_copy):
                rp_res = submit(parked_backfill, sess_park, messages_history=False)
                ev_park = wait_done(rp_res)[-1]
            assert ev_park.get('status') == 'completed', ev_park
            assert ev_park.get('tui_diagnostic', {}).get('checkpoint_resume') == 'parked_tool', ev_park
            assert created_actors[-1].native_history is None

            # 5. P0-1 回归：启用 history_prompt_key 的分叉工作区在工具循环结束后，取消带 ID 追问再以无 ID 剥离文本重试必须命中防重！
            sess_cancel = '5' * 64
            u_c0 = {'role': 'user', 'parts': [{'text': '前置旧问题'}]}
            m_c0 = {'role': 'model', 'parts': [{'text': '前置旧回答'}]}
            u_c1 = {'role': 'user', 'parts': [{'text': 'gemini-lead-text'}]}
            tool_waiting.clear()
            rc1 = submit([u_c0, m_c0, u_c1], sess_cancel, messages_history=False, tui_history_fork=True)
            assert tool_waiting.wait(5)
            mc1 = {'role': 'model', 'parts': [{'functionCall': {'id': 'call_g1', 'name': 'Read', 'args': {'path': 'a.txt'}}}]}
            uc2 = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_g1', 'name': 'Read', 'response': {'text': 'ca'}}}]}
            assert finish_tools(rc1, [u_c0, m_c0, u_c1, mc1, uc2])['type'] == 'tools_finished'
            tool_waiting.clear()
            rc2 = submit([u_c0, m_c0, u_c1, mc1, uc2], sess_cancel, messages_history=False,
                         previous_tool_attempt=rc1, previous_tool_revision=owner.revision)
            assert tool_waiting.wait(5)
            mc2 = {'role': 'model', 'parts': [{'functionCall': {'id': 'call_g2', 'name': 'Read', 'args': {'path': 'b.txt'}}}]}
            uc3 = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_g2', 'name': 'Read', 'response': {'text': 'cb'}}}]}
            assert finish_tools(rc2, [u_c0, m_c0, u_c1, mc1, uc2, mc2, uc3])['type'] == 'tools_finished'
            rc3 = submit([u_c0, m_c0, u_c1, mc1, uc2, mc2, uc3], sess_cancel, messages_history=False,
                         previous_tool_attempt=rc2, previous_tool_revision=owner.revision)
            assert wait_done(rc3)[-1].get('status') == 'completed'
            # 带 ID 追问进入取消（保留中断检查点并落盘取消回执）
            cancel_with_id = [u_c0, m_c0, u_c1, mc1, uc2, mc2, uc3,
                              {'role': 'model', 'parts': [{'text': '工具循环完成结论'}]},
                              {'role': 'user', 'parts': [{'text': 'gemini-cancel-wait'}]}]
            cancel_entered.clear()
            rc_wait = submit(cancel_with_id, sess_cancel, messages_history=False)
            assert cancel_entered.wait(5)
            owner.cancel(rc_wait, 13)
            ev_cancel = wait_done(rc_wait)[-1]
            assert ev_cancel.get('status') == 'cancelled', ev_cancel
            # 无 ID 等价历史重试同一问题必须被取消回执拦截！
            cancel_noid = [
                u_c0, m_c0, u_c1,
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'a.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'ca'}}}]},
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'b.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'cb'}}}]},
                {'role': 'model', 'parts': [{'text': '工具循环完成结论'}]},
                {'role': 'user', 'parts': [{'text': 'gemini-cancel-wait'}]},
            ]
            try:
                submit(cancel_noid, sess_cancel, messages_history=False)
                raise AssertionError('无 ID 等价历史重试已取消追问必须被防重拦截')
            except supervisor.InputError as err:
                assert str(err) == 'agy_tui_turn_cancelled', str(err)

            # 6. P1-1 回归：已有结构化历史 H 收到增量单轮 [Q] 后，截短 [Q, A, Q2] 必须拒绝，完整无 ID [H, Q, A, Q2] 复用同活进程！
            actors_before_inc = len(created_actors)
            q_inc = {'role': 'user', 'parts': [{'text': '增量提问'}]}
            r_inc = submit([q_inc], sess, messages_history=False)
            assert wait_done(r_inc)[-1].get('status') == 'completed'
            assert len(created_actors) == actors_before_inc
            a_inc = {'role': 'model', 'parts': [{'text': 'final:增量提问'}]}
            # 截短历史（缺失前序 H）必须被拒绝！
            r_trunc = submit([q_inc, a_inc, {'role': 'user', 'parts': [{'text': '截短重试'}]}], sess, messages_history=False)
            rej_trunc = wait_done(r_trunc)[-1]
            assert rej_trunc.get('type') == 'rejected' and rej_trunc.get('code') == 'agy_tui_history_mismatch', rej_trunc
            # 完整无 ID 历史（含前序 H + 增量 Q + A）必须命中同一活进程！
            full_after_inc = [
                *restored_text_followup,
                {'role': 'model', 'parts': [{'text': 'final:恢复原正文续问'}]},
                q_inc, a_inc,
                {'role': 'user', 'parts': [{'text': '完整无ID续问'}]},
            ]
            r_full_inc = submit(full_after_inc, sess, messages_history=False)
            assert wait_done(r_full_inc)[-1].get('status') == 'completed'
            assert len(created_actors) == actors_before_inc

            # 7. P1-2 / P2-1 回归：历史裸工具调用在停放前缀与 ready 检查点中均严禁后续注入非空正文（且对照干净历史可复用）！
            sess_bare2 = '6' * 64
            u_b2 = {'role': 'user', 'parts': [{'text': 'gemini-bare-call'}]}
            tool_waiting.clear()
            rb2 = submit([u_b2], sess_bare2, messages_history=False)
            assert tool_waiting.wait(5)
            mb2 = {'role': 'model', 'parts': [{'functionCall': {'id': 'call_bare', 'name': 'Read', 'args': {'path': 'bare.txt'}}}]}
            ub2 = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_bare', 'name': 'Read', 'response': {'text': 'b-ok'}}}]}
            assert finish_tools(rb2, [u_b2, mb2, ub2])['type'] == 'tools_finished'
            tool_waiting.clear()
            rb2_next = submit([u_b2, mb2, ub2], sess_bare2, messages_history=False,
                              previous_tool_attempt=rb2, previous_tool_revision=owner.revision)
            assert tool_waiting.wait(5)
            # 先把第二轮停放，验证停放前缀中向第一轮裸调用注入非空正文会被拒！
            parked_b2 = created_actors[-1]
            parked_b2.after_planner = parked_b2.step
            parked_b2.caller.batch = {
                'session': parked_b2.resume, 'step': parked_b2.step, 'results': None,
                'planner_sha256': '3' * 64, 'calls': [{'id': 'call_g2', 'name': 'Read', 'args': {'path': 'b.txt'}}],
            }
            pf2 = str(uuid4())
            pd2 = Event()
            owner.finish_tools({'request_id': pf2, 'previous_request_id': rb2_next, 'api_token_id': 13,
                                'body': {'tuiPark': True}}, pd2)
            assert pd2.wait(5)
            assert wait_done(rb2_next)[-1].get('status') == 'completed'
            injected_parked_prefix = [
                u_b2,
                {'role': 'model', 'parts': [{'text': '历史裸调用注入伪正文'}, {'functionCall': {'name': 'Read', 'args': {'path': 'bare.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'b-ok'}}}]},
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'b.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'b2-ok'}}}]},
            ]
            try:
                submit(injected_parked_prefix, sess_bare2, messages_history=False)
                raise AssertionError('停放前缀向历史裸工具调用注入非空正文必须拒绝')
            except supervisor.InputError as err:
                assert str(err) == 'gemini_pending_history_mismatch', str(err)
            # 带原始 ID 恢复后进入 ready（确保落盘 gemini_history_key != public_key 与 gemini_bare_call_turns=[1]），
            # 用真实返回的模型结论分别验证：注入伪正文必须拒绝 + 干净无 ID 对照必须复用同进程！
            clean_parked_b2_with_id = [
                u_b2, mb2, ub2,
                {'role': 'model', 'parts': [{'functionCall': {'id': 'call_g2', 'name': 'Read', 'args': {'path': 'b.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_g2', 'name': 'Read', 'response': {'text': 'b2-ok'}}}]},
            ]
            with patch.object(supervisor.tui_native_history, 'resume_copy', side_effect=fake_resume_copy):
                rb2_res = submit(clean_parked_b2_with_id, sess_bare2, messages_history=False)
                assert wait_done(rb2_res)[-1].get('status') == 'completed'
            actors_after_bare_ready = len(created_actors)
            actual_bare_reply = 'final:根据本轮已提供的工具结果继续完成原任务。'
            injected_ready_followup = [
                u_b2,
                {'role': 'model', 'parts': [{'text': 'ready后注入伪正文'}, {'functionCall': {'name': 'Read', 'args': {'path': 'bare.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'b-ok'}}}]},
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'b.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'b2-ok'}}}]},
                {'role': 'model', 'parts': [{'text': actual_bare_reply}]},
                {'role': 'user', 'parts': [{'text': '追问'}]},
            ]
            r_inj_ready = submit(injected_ready_followup, sess_bare2, messages_history=False)
            rej_inj_ready = wait_done(r_inj_ready)[-1]
            assert rej_inj_ready.get('type') == 'rejected' and rej_inj_ready.get('code') == 'agy_tui_history_mismatch', rej_inj_ready
            # 配对正测：完全相同真实回复且未篡改裸调用正文 -> 通过 gemini_history_key 复用同一活进程！
            clean_ready_followup = [
                u_b2,
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'bare.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'b-ok'}}}]},
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'b.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'b2-ok'}}}]},
                {'role': 'model', 'parts': [{'text': actual_bare_reply}]},
                {'role': 'user', 'parts': [{'text': '干净无ID续问'}]},
            ]
            r_clean_ready = submit(clean_ready_followup, sess_bare2, messages_history=False)
            assert wait_done(r_clean_ready)[-1].get('status') == 'completed'
            assert len(created_actors) == actors_after_bare_ready

            # 8. P1-3 回归：旧内核落盘的 gemini_prefix_key（缺失 gemini_bare_call_turns）升级后：
            #    保留原正文仍可正常停放恢复，但向旧停放裸调用注入非空正文时 fail-closed 拒绝！
            sess_legacy = '7' * 64
            u_l0 = {'role': 'user', 'parts': [{'text': '第一问'}]}
            m_l0 = {'role': 'model', 'parts': [{'text': '第一批前导文本'}, {'functionCall': {'id': 'call_old_1', 'name': 'Read', 'args': {'path': 'old.txt'}}}]}
            u_l1 = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_old_1', 'name': 'Read', 'response': {'text': 'old-res'}}}]}
            m_l1 = {'role': 'model', 'parts': [{'text': '第一批回答'}]}
            u_l2 = {'role': 'user', 'parts': [{'text': 'gemini-park-lead-text'}]}
            legacy_prefix = [u_l0, m_l0, u_l1, m_l1, u_l2]
            tool_waiting.clear()
            rl = submit(legacy_prefix, sess_legacy, messages_history=False, tui_history_fork=True)
            assert tool_waiting.wait(5)
            legacy_actor = created_actors[-1]
            legacy_actor.after_planner = legacy_actor.step
            legacy_actor.caller.batch = {
                'session': legacy_actor.resume, 'step': legacy_actor.step, 'results': None,
                'planner_sha256': '4' * 64, 'calls': [{'id': 'call_p1', 'name': 'Read', 'args': {'path': 'p.txt'}}],
            }
            pfl = str(uuid4())
            pdl = Event()
            owner.finish_tools({'request_id': pfl, 'previous_request_id': rl, 'api_token_id': 13,
                                'body': {'tuiPark': True}}, pdl)
            assert pdl.wait(5)
            assert wait_done(rl)[-1].get('status') == 'completed'
            legacy_origin = supervisor.hashlib.sha256(
                supervisor.json.dumps([27, '5' * 32, 1, 13, sess_legacy]).encode()
            ).hexdigest()
            legacy_ws = supervisor._digest([legacy_origin, rl])
            legacy_state_path = owner.sessions / legacy_ws / 'session.json'
            legacy_state = supervisor.read_private(legacy_state_path)
            legacy_state['parked_tool']['gemini_prefix_key'] = supervisor._parked_prefix_key(
                legacy_prefix, messages=False, strip_model_call_text=False,
            )
            legacy_state['parked_tool'].pop('gemini_bare_call_turns', None)
            supervisor.atomic_json(legacy_state_path, legacy_state)
            routes_dir = owner.sessions / legacy_origin / 'history-workspaces'
            for route_file in list(routes_dir.glob('*.json')):
                route_file.unlink()
            old_park_route = supervisor._parked_prefix_key(
                [*legacy_prefix, {'role': 'model', 'parts': [{'text': '准备停放前导文本'}, {'functionCall': {'id': 'call_p1', 'name': 'Read', 'args': {'path': 'p.txt'}}}]}],
                messages=False, strip_model_call_text=False,
            )
            supervisor.atomic_json(
                routes_dir / (supervisor._digest(['model', 'gemini-4-neon-xhigh', old_park_route]) + '.json'),
                {'scope': legacy_ws},
            )
            legacy_backfill = [
                u_l0,
                {'role': 'model', 'parts': [{'text': '第一批前导文本'}, {'functionCall': {'name': 'Read', 'args': {'path': 'old.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'old-res'}}}]},
                m_l1, u_l2,
                {'role': 'model', 'parts': [{'text': '准备停放前导文本'}, {'functionCall': {'name': 'Read', 'args': {'path': 'p.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'legacy-ok'}}}]},
            ]
            with patch.object(supervisor.tui_native_history, 'resume_copy', side_effect=fake_resume_copy):
                rl_res = submit(legacy_backfill, sess_legacy, messages_history=False)
                ev_legacy = wait_done(rl_res)[-1]
            assert ev_legacy.get('status') == 'completed', ev_legacy
            assert ev_legacy.get('tui_diagnostic', {}).get('checkpoint_resume') == 'parked_tool', ev_legacy

            # 8b. Round-2 P1-3 fail-closed 回归：旧内核停放检查点缺失 gemini_bare_call_turns 且前文含裸调用时，
            #     虽然新旧摘要对裸调用同值，但向历史裸调用注入非空正文必须 fail-closed 拒绝（不得放行宽松归一化），
            #     未篡改裸调用的干净回填则仍经 strip_model_call_text=False 兼容恢复！
            sess_legacy_bare = 'a' * 64
            u_lb0 = {'role': 'user', 'parts': [{'text': '旧裸第一问'}]}
            m_lb0 = {'role': 'model', 'parts': [{'functionCall': {'id': 'call_lb_1', 'name': 'Read', 'args': {'path': 'lb.txt'}}}]}
            u_lb1 = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_lb_1', 'name': 'Read', 'response': {'text': 'lb-res'}}}]}
            m_lb1 = {'role': 'model', 'parts': [{'text': '旧裸第一答'}]}
            u_lb2 = {'role': 'user', 'parts': [{'text': 'gemini-park-lead-text'}]}
            legacy_bare_prefix = [u_lb0, m_lb0, u_lb1, m_lb1, u_lb2]
            tool_waiting.clear()
            rlb = submit(legacy_bare_prefix, sess_legacy_bare, messages_history=False)
            assert tool_waiting.wait(5)
            lb_actor = created_actors[-1]
            lb_actor.after_planner = lb_actor.step
            lb_actor.caller.batch = {
                'session': lb_actor.resume, 'step': lb_actor.step, 'results': None,
                'planner_sha256': '5' * 64, 'calls': [{'id': 'call_p1', 'name': 'Read', 'args': {'path': 'p.txt'}}],
            }
            pflb = str(uuid4())
            pdlb = Event()
            owner.finish_tools({'request_id': pflb, 'previous_request_id': rlb, 'api_token_id': 13,
                                'body': {'tuiPark': True}}, pdlb)
            assert pdlb.wait(5)
            assert wait_done(rlb)[-1].get('status') == 'completed'
            lb_scope = supervisor.hashlib.sha256(
                supervisor.json.dumps([27, '5' * 32, 1, 13, sess_legacy_bare]).encode()
            ).hexdigest()
            lb_state_path = owner.sessions / lb_scope / 'session.json'
            lb_state = supervisor.read_private(lb_state_path)
            lb_state['parked_tool']['gemini_prefix_key'] = supervisor._parked_prefix_key(
                legacy_bare_prefix, messages=False, strip_model_call_text=False,
            )
            lb_state['parked_tool'].pop('gemini_bare_call_turns', None)
            supervisor.atomic_json(lb_state_path, lb_state)
            injected_legacy_bare = [
                u_lb0,
                {'role': 'model', 'parts': [{'text': '伪造旧裸调用正文'}, {'functionCall': {'name': 'Read', 'args': {'path': 'lb.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'lb-res'}}}]},
                m_lb1, u_lb2,
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'p.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'lb-ok'}}}]},
            ]
            try:
                submit(injected_legacy_bare, sess_legacy_bare, messages_history=False)
                raise AssertionError('旧停放检查点缺失 gemini_bare_call_turns 时向历史裸调用注入非空正文必须 fail-closed 拒绝')
            except supervisor.InputError as err:
                assert str(err) == 'gemini_pending_history_mismatch', str(err)
            clean_legacy_bare = [
                u_lb0,
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'lb.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'lb-res'}}}]},
                m_lb1, u_lb2,
                {'role': 'model', 'parts': [{'functionCall': {'name': 'Read', 'args': {'path': 'p.txt'}}}]},
                {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'lb-ok'}}}]},
            ]
            with patch.object(supervisor.tui_native_history, 'resume_copy', side_effect=fake_resume_copy):
                rlb_res = submit(clean_legacy_bare, sess_legacy_bare, messages_history=False)
                ev_lb = wait_done(rlb_res)[-1]
            assert ev_lb.get('status') == 'completed', ev_lb
            assert ev_lb.get('tui_diagnostic', {}).get('checkpoint_resume') == 'parked_tool', ev_lb

            # 9. Round-2 P1-1 回归：启用 history_prompt_key 的分叉工作区在热续交付失败写入 tool_recovery_key 后，
            #    Messages 与 Gemini 双协议原样冷恢复（cold_receipt, len(history)==len(contents)）均不得误判失配！
            for idx, is_msg in enumerate((True, False)):
                sess_rec = chr(ord('8') + idx) * 64
                u_r0 = {'role': 'user', 'parts': [{'text': '恢复旧问'}]}
                m_r0 = {'role': 'model', 'parts': [{'text': '恢复旧答'}]}
                u_r1 = {'role': 'user', 'parts': [{'text': 'tool-fail-after-deliver'}]}
                tool_waiting.clear()
                rr1 = submit([u_r0, m_r0, u_r1], sess_rec, messages_history=is_msg, tui_history_fork=True)
                assert tool_waiting.wait(5)
                mr1 = {'role': 'model', 'parts': [{'functionCall': {'id': 'call_fail_1', 'name': 'Read', 'args': {'path': 'fail.txt'}}}]}
                ur2 = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call_fail_1', 'name': 'Read', 'response': {'text': 'fail-res'}}}]}
                rec_history = [u_r0, m_r0, u_r1, mr1, ur2]
                assert finish_tools(rr1, rec_history)['type'] == 'tools_finished'
                rr2 = submit(rec_history, sess_rec, messages_history=is_msg,
                             previous_tool_attempt=rr1, previous_tool_revision=owner.revision)
                ev_fail = wait_done(rr2)[-1]
                assert ev_fail.get('status') == 'error' and ev_fail.get('tool_history_ready') is True, ev_fail
                # 原样冷恢复重试必须命中 tool_recovery_key 并成功收口！
                rr3 = submit(rec_history, sess_rec, messages_history=is_msg)
                ev_rec = wait_done(rr3)[-1]
                assert ev_rec.get('status') == 'completed', (is_msg, ev_rec)
        finally:
            owner.close()
"""
        subprocess.run([sys.executable, '-I', '-c', program, str(candidate), str(artifact.REPO / 'services/orchestrator')],
                       check=True, timeout=60)



