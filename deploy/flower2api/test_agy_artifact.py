"""用合成压缩映像验证处理产物准备和原子交付，全部断开外部下载。"""
import hashlib
import io
import lzma
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agy_artifact as artifact


class AgyArtifactTests(unittest.TestCase):
    """覆盖缓存、压缩身份与实际解码边界。"""

    def setUp(self) -> None:
        """准备独立小型执行映像和固定摘要。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.image = b'synthetic-fixed-image' * 200
        self.archive = lzma.compress(self.image)
        self.source = self.root / 'existing.xz'
        self.source.write_bytes(self.archive)
        constants = patch.multiple(artifact, ARCHIVE_BYTES=len(self.archive),
            ARCHIVE_SHA256=hashlib.sha256(self.archive).hexdigest(), SOURCE_BYTES=len(self.image),
            SOURCE_SHA256=hashlib.sha256(self.image).hexdigest(), BLOCK=1024)
        constants.start()
        self.addCleanup(constants.stop)

    def test_export_and_prepare_reuse_existing_processed_bytes(self) -> None:
        """导出只包含固定附件，准备得到相同执行映像。@return 无。"""
        output = self.root / 'export'
        value = artifact.export_artifact(self.source, output)
        self.assertEqual({artifact.ASSET, 'agy-artifact.json'}, {p.name for p in output.iterdir()})
        self.assertEqual(self.archive, (output / artifact.ASSET).read_bytes())
        self.assertEqual(hashlib.sha256(self.image).hexdigest(), value['image']['sha256'])
        with patch.object(artifact, 'urlopen') as download:
            binary = artifact.prepare(self.root / 'prepared', output / artifact.ASSET)
            self.assertEqual(self.image, binary.read_bytes())
            self.assertEqual(binary, artifact.prepare(binary.parent))
            download.assert_not_called()

    def test_cold_cache_reads_only_own_artifact_then_reuses_cache(self) -> None:
        """冷缓存读取自有附件，后续准备沿压缩缓存接续。@return 无。"""
        with patch.object(artifact, 'urlopen', return_value=io.BytesIO(self.archive)) as download:
            binary = artifact.prepare(self.root / 'prepared')
            download.assert_called_once_with(artifact.URL, timeout=60)
            binary.unlink()
            self.assertEqual(self.image, artifact.prepare(binary.parent).read_bytes())
            self.assertEqual(1, download.call_count)

    def test_changed_compressed_identity_never_publishes_output(self) -> None:
        """解码相同但压缩身份变化仍拒绝。@return 无。"""
        with patch.object(artifact, 'ARCHIVE_SHA256', '0' * 64):
            with self.assertRaises(ValueError):
                artifact.prepare(self.root / 'prepared', self.source)
        self.assertFalse((self.root / 'prepared/agy-1.5.9').exists())

    def test_truncated_trailing_and_concatenated_streams_are_rejected(self) -> None:
        """压缩协议边界独立于外层摘要，尾随与拼接不被接受。@return 无。"""
        for number, data in enumerate([self.archive[:-2], self.archive + b'tail', self.archive * 2]):
            with self.subTest(number=number):
                path = self.root / f'bad-{number}.xz'
                path.write_bytes(data)
                with patch.multiple(artifact, ARCHIVE_BYTES=len(data), ARCHIVE_SHA256=hashlib.sha256(data).hexdigest()):
                    with self.assertRaises((ValueError, lzma.LZMAError)):
                        artifact.prepare(self.root / f'prepared-{number}', path)
                self.assertFalse((self.root / f'prepared-{number}/agy-1.5.9').exists())

    def test_oversized_or_wrong_decoded_image_is_rejected(self) -> None:
        """解码预算和完整执行体摘要均独立核对。@return 无。"""
        for changes in [{'SOURCE_BYTES': len(self.image) - 1}, {'SOURCE_SHA256': '0' * 64}]:
            with self.subTest(changes=changes), patch.multiple(artifact, **changes):
                with self.assertRaises(ValueError):
                    artifact.prepare(self.root / 'prepared', self.source)
        self.assertFalse((self.root / 'prepared/agy-1.5.9').exists())

    def test_cache_links_and_corruption_are_rejected(self) -> None:
        """缓存链接及同长度损坏拒绝进入镜像输入。@return 无。"""
        folder = self.root / 'prepared'
        folder.mkdir()
        target = folder / 'agy-1.5.9'
        raw = self.root / 'raw'
        raw.write_bytes(self.image)
        target.symlink_to(raw)
        with self.assertRaises(ValueError):
            artifact.prepare(folder)
        target.unlink()
        target.write_bytes(b'0' * len(self.image))
        with self.assertRaises(ValueError):
            artifact.prepare(folder)

    def test_download_failure_leaves_no_accepted_cache(self) -> None:
        """下载中断保留原子交付边界。@return 无。"""
        with patch.object(artifact, 'urlopen', side_effect=OSError('synthetic disconnect')):
            with self.assertRaises(OSError):
                artifact.prepare(self.root / 'prepared')
        self.assertEqual([], list((self.root / 'prepared').iterdir()))


class AgyRegistrationTests(unittest.TestCase):
    """验证正式源码交付的登记配套及原子输出。"""

    def test_supervisors_receive_a_full_gateway_request(self) -> None:
        """核对 100 MiB 正文及其额外元数据能完整到达每个监督器的提交入口。@return 无。"""
        program = r"""
import importlib
import sys
from unittest.mock import Mock, patch
sys.path[:0] = sys.argv[1:3]
module = importlib.import_module('agy_runtime.' + sys.argv[3])
name = 'TuiSupervisor' if sys.argv[3] == 'tui_supervisor' else 'Supervisor'
owner = Mock()
with patch.object(module, name, return_value=owner), patch.object(module, 'read_private'), patch.object(sys, 'argv', ['supervisor', '--config', 'unused']):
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
        with tempfile.TemporaryFile() as stream:
            stream.write(b'{"schema_version":1,"type":"submit","body":' + prefix)
            block = b'x' * (1024 * 1024)
            blocks, tail = divmod(text_bytes, len(block))
            for _ in range(blocks):
                stream.write(block)
            stream.write(block[:tail] + suffix + b'}\n')
            for candidate, module in [(None, 'supervisor'), ('native', 'supervisor'),
                                      ('tui', 'supervisor'), ('tui', 'tui_supervisor')]:
                root = (artifact.REPO / f'agy-candidates/{candidate}-1.5.20/services/orchestrator'
                        if candidate else platform)
                with self.subTest(candidate=candidate, module=module):
                    stream.seek(0)
                    subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program,
                                    str(root), str(platform), module, str(text_bytes)], stdin=stream, check=True)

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
from agy_runtime.tui_supervisor import TuiSupervisor
owner = TuiSupervisor.__new__(TuiSupervisor)
owner.condition, owner.controls, owner.receipts = Condition(), {}, {}
events = []
owner.emit = lambda kind, *args, **fields: events.append(kind)
rows = [{'role':'user','parts':[{'text':'原问题'}]}]
call = {'name':'lookup', 'id':'only-one', 'args':{}}
job = SimpleNamespace(api_token_id=1, calls=[call], receipt=None, until=time.monotonic()+60,
    cancelled=Event(), park_requested=False, model_parts=[{'functionCall':call}],
    value={'body':{'contents':rows}, 'tool_definitions':[]})
owner.jobs = {'source':job}
def finish(**settings):
    result = {'name':'lookup','id':'only-one','response':{'ok':True}, **settings}
    body = {'contents':[*rows, {'role':'model','parts':job.model_parts},
                        {'role':'user','parts':[{'functionResponse':result}]}]}
    done = Event()
    owner.finish_tools({'request_id':'test','previous_request_id':'source','api_token_id':1,'body':body}, done)
    assert done.is_set()
    return events[-1]
for bad in ({'willContinue':True}, {'willContinue':0}, {'scheduling':'SILENT'}, {'parts':[{'text':'额外内容'}]}, {'id':'other'}):
    assert finish(**bad) == 'control_error' and job.receipt is None
settings = {'willContinue':False,'scheduling':'WHEN_IDLE','parts':[]}
assert finish(**settings) == 'tools_finished'
first = job.receipt
assert finish(**settings) == 'tools_finished' and job.receipt is first
assert first[1] == [{'id':'only-one','name':'lookup','response':{'ok':True}}]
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
    return tui_supervisor._messages_auxiliary({'body': body, 'messages_history': messages}, text)

with patch.object(tui_supervisor, 'SUGGESTION_SHA', sha256(prompt.encode()).hexdigest()):
    assert classify(prompt) == 'suggestion'
    assert classify(prompt, messages=False) is None
    assert classify('[SUGGESTION MODE: 用户自己的问题]') is None

with tempfile.TemporaryDirectory() as directory:
    home = Path(directory)
    archive = home / interactive.TRANSCRIPT / session / '.system_generated/logs/transcript_full.jsonl'
    archive.parent.mkdir(parents=True)

    def read(*rows, allow=True):
        archive.write_text(''.join(json.dumps(row) + '\n' for row in (first, *rows)))
        return interactive._answer(home, session, 0, prompt, model, allow_empty_suggestion=allow)[1]

    for row in (planner, {**planner, 'content': ''}):
        assert read(row) == {'session': session, 'step': 2, 'text': '',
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
tool = {'name': 'read', 'id': 'source-id', 'args': {}}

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
            actor.terminal = SimpleNamespace(pending=False, has_error_card=False,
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
        raw_call = b'\x0a\x09source-id\x12' + bytes([len(native)]) + native + b'\x1a\x02{}'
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
            else:
                assert 'capture_status' not in event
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
        submission(27, {'toolConfig': {'functionCallingConfig': {'mode': 'ANY'}}}),
        submission(28, {'contents': [{'parts': [{'text': 'synthetic\x07prompt'}]}]}),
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
        ('agy_tui_terminal_text_unsupported', '/body/contents/0/parts'),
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

    def test_tui_streaming_import_uses_full_history_within_native_budget(self) -> None:
        """核对监督器按流式能力和真实字节预算选择历史读页。@return 无。"""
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
    with (patch.object(supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}),
          patch.object(supervisor, 'ImagePool'), patch.object(supervisor, 'Output'),
          patch.object(supervisor.TuiSupervisor, '_turn', return_value=(reply, None, None)) as turn):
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
                assert turn.call_count == number
                return turn.call_args.args[3]['client_history']

            complete = '历史开头' + '字' * 16000 + '历史末尾'
            inline = import_history(1, complete, True)
            assert len(inline.pages) > 6 and inline.reader is None
            assert complete in inline.prompt('当前问题', inline.reader)
            assert import_history(2, complete, False).reader == 'read_client_history'
            assert import_history(3, '字' * 64000, True).reader == 'read_client_history'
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

    def test_tui_releases_failed_session_and_keeps_submitted_prompt_guard(self) -> None:
        """覆盖进程退出、终态暂存失败和同会话的安全冷恢复。@return 无。"""
        candidate = artifact.REPO / 'agy-candidates/tui-1.5.20/services/orchestrator'
        program = r"""
import os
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

system_prompt.RULE_FILE = Path(sys.argv[2]) / 'agy_runtime/resources/system-prompt-homoglyph-v1.json'
submitted, exit_process, tool_waiting = Event(), Event(), Event()
events, actors, delivered, prompts = [], [], [], []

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
    def __init__(self, image, folder, snapshot, proxy, model, previous, *, tools=None, history=None, system=''):
        self.home = folder
        self.tools = tools or []
        self.history = history
        self.closed = False
        self.caller = None
        self.terminal = SimpleNamespace(process=Mock())
        self.terminal.process.poll.return_value = None
        self.terminal.close = Mock(side_effect=self.stop)
        actors.append(self)

    def stop(self):
        self.terminal.process.poll.return_value = 1

    def ask(self, prompt, until, cancelled, *, before_write, **options):
        before_write()
        prompts.append((prompt, options.get('images')))
        answer = {'session': str(UUID(int=len(actors))), 'worker_id': str(UUID(int=99)),
                  'step': 1, 'text': '合成回复', 'usage': {}}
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
        if prompt == '子轮交接':
            answer['calls'] = [{'id': 'child-result', 'name': 'SubagentHandback', 'args': {'summary': '合成子轮结果'}}]
        return answer

    def resume_tools(self, results, until, cancelled, *, on_delivered, **options):
        delivered.extend(results)
        on_delivered()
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
          patch.object(supervisor.interactive, 'Conversation', Actor)):
        output.return_value.emit.side_effect = capture
        owner = supervisor.TuiSupervisor(config)
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)

        def submit(number, contents, session='a' * 64, tools=None, generation=1, **handoff):
            request = str(UUID(int=number))
            owner.submit({'type': 'submit', 'schema_version': 1, **binding, 'request_id': request,
                'client_session': session, 'credential_snapshot': {'account_id': 14, 'credential_generation': generation,
                    'access_token': f'synthetic-token-{generation}', 'expires_at': now + 60000, 'email': 'agent@example.invalid'},
                'api_token_id': 3, 'model': 'gemini-3.8-flash-low', 'native_model': 'MODEL_GEMINI_3_8_FLASH',
                'deadline_unix_ms': now + 20000, 'capture_enabled': False,
                'body': {'contents': contents, **({'tools': tools} if tools else {})}, **handoff})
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
            assert settle(failed)[-1]['status'] == 'error'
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

            tools = [{'functionDeclarations': [{'name': 'Agent', 'parametersJsonSchema': {'type': 'object'}}]}]
            waiting = submit(7, [row('工具等待')], session='b' * 64, tools=tools)
            assert tool_waiting.wait(3)
            assert owner.cancel(waiting, 3)
            assert settle(waiting)[-1]['status'] == 'cancelled'
            assert actors[-1].closed

            tool_waiting.clear()
            first = submit(8, [row('回填超时')], session='c' * 64, tools=tools)
            assert tool_waiting.wait(3)
            call = {'name': 'Agent', 'id': 'native-call', 'args': {'prompt': '合成派工'}}
            result = {'id': 'native-call', 'name': 'Agent', 'response': {'content': '合成工具结果'}}
            history = [row('回填超时'), {'role': 'model', 'parts': [{'text': '合成回复'}, {'functionCall': call}]},
                       {'role': 'user', 'parts': [{'functionResponse': result}]}]
            owner.finish_tools({'request_id': str(UUID(int=20)), 'previous_request_id': first,
                'api_token_id': 3, 'body': {'contents': history}}, Event())
            handoff = {'previous_tool_attempt': first, 'previous_tool_revision': owner.revision}
            timed_out = submit(9, history, session='c' * 64, tools=tools, **handoff)
            assert settle(timed_out)[-1]['status'] == 'cancelled'
            assert delivered == [result] and actors[-1].closed
            try:
                submit(10, history, session='c' * 64, tools=tools, **handoff)
            except InputError as error:
                assert str(error) == 'tool_continuation_identity'
            else:
                raise AssertionError('已退出原轮被再次认领')
            changed = [{**result, 'response': {'content': '被替换的工具结果'}}]
            wrong = [*history[:-1], {'parts': [{'functionResponse': changed[0]}]}, row('继续')]
            assert settle(submit(11, wrong, session='c' * 64))[-1]['code'] == 'agy_tui_history_mismatch'
            flags = {'session': 'c' * 64, 'tui_tool_followup': True, 'messages_history': True}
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
            assert settle(submit(13, initial, session='d' * 64, messages_history=True))[-1]['status'] == 'completed'
            main_scope, main = next(reversed(owner.idle.items()))
            state = owner.sessions / main_scope / 'session.json'
            checkpoint = state.read_bytes()
            public = [*initial, row('合成回复', 'model')]
            auxiliary = ('The user stepped away and is coming back. Recap in under 40 words, 1-2 plain sentences, '
                         'no markdown. Lead with the overall goal and current task, then the one next action. '
                         'Skip root-cause narrative, fix internals, secondary to-dos, and em-dash tangents.')
            assert settle(submit(14, [*public, row(auxiliary)], session='d' * 64, messages_history=True))[-1]['status'] == 'completed'
            assert state.read_bytes() == checkpoint and actors[-1].closed and actors[-1].home != main.actor.home
            title = ("<session>\n合成记录\n</session>\n\nWrite the title in the predominant language of the session "
                     "— a stray word or code token in another language doesn't change it, and neither does the English of these instructions.")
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
                                 messages_history=True)
                assert settle(resumed)[-1]['status'] == 'completed'
                assert state.read_bytes() != checkpoint
            assert owner.idle[main_scope].actor is main.actor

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
        finally:
            exit_process.set()
            owner.close()
"""
        subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program, str(candidate),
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
        ({'inlineData':{'mimeType':'application/pdf','data':data}}, 'inlineData/mimeType','unsupported_gemini_media_type'),
        ({'inline_data':{'mime_type':'video/mp4','data':data}}, 'inline_data/mime_type','unsupported_gemini_media_type'),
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
        for candidate in ('native', 'tui'):
            with self.subTest(candidate=candidate):
                root = artifact.REPO / f'agy-candidates/{candidate}-1.5.20/services/orchestrator'
                subprocess.run([sys.executable, '-B', '-E', '-S', '-c', program,
                                str(root), str(artifact.REPO / 'services/orchestrator'), candidate], check=True)

    def test_registration_rebuild_matches_frozen_release(self) -> None:
        """禁用站点依赖后实际编译并登记两个候选，核对归档和收据。@return 无。"""
        with tempfile.TemporaryDirectory() as temporary:
            subprocess.run([sys.executable, '-B', '-E', '-S', artifact.__file__,
                'prepare-registration', '--directory', temporary], check=True, stdout=subprocess.DEVNULL)
            target = Path(temporary) / artifact.REGISTRATION_ARCHIVE
            self.assertEqual(artifact.REGISTRATION_BYTES, target.stat().st_size)
            self.assertEqual(artifact.REGISTRATION_SHA256, hashlib.sha256(target.read_bytes()).hexdigest())
            with tarfile.open(target, 'r:gz') as archive:
                files = {item.name for item in archive.getmembers() if item.isfile()}
            self.assertEqual(76, len(files))
            self.assertEqual({f'{identifier}/kernel.json' for identifier in artifact.REGISTRATION_KERNELS},
                {name for name in files if name.endswith('/kernel.json')})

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
