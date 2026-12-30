"""在断网的合成原生库上回放 AstrBot 追问、停放工具和受管安装。"""
import base64
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from queue import Queue
import sqlite3
import tempfile
from threading import Event
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import DEFAULT, Mock, patch
from uuid import uuid4

from agy_environment import clear_work_copies
from agy_runtime import interactive, system_prompt, tui_caller_tools, tui_supervisor
from agy_runtime.contract import InputError
from runtime_files import atomic_json

STEER = "\n<system_reminder>\nThis is a steer for the current turn. If it changes your plan, first explain the adjustment in 1–2 sentences of user-visible text, then continue.\n</system_reminder>"
QUESTION = {'role': 'user', 'parts': [{'text': '继续'}]}
ANSWER = {'role': 'model', 'parts': [{'text': '合成输出'}]}
CALL = {'id': 'batch-1', 'name': 'Read', 'args': {'path': 'sample.txt'}}
REPLY = {'role': 'user', 'parts': [{'functionResponse': {
    'name': 'Read', 'id': CALL['id'], 'response': {'result': '唯一交付'}}}]}
TOOL = {'name': 'Read', 'description': '读取', 'parameters': {'type': 'object'}}
EXTENSION = '\n\n<system-reminder>\nSessionStart\n- exact-Skill: 合成说明\n</system-reminder>'
HOOK = '\n\n<system-reminder>\nUserPromptSubmit hook additional context: 第一轮\n</system-reminder>'


class FixtureActor:
    """模拟 CLI，持久化对话坐标并记录每次构造时加载的历史。"""

    def __init__(self, image, folder, snapshot, proxy, model, previous, **kwargs):
        """建立合成工作目录。@param image,folder,snapshot,proxy,model,previous,kwargs 原生构造参数。@return 无。"""
        self.home = folder / 'home'
        self.tools = kwargs.get('tools', [])
        self.inherit_mcp = bool(self.tools)
        self.alive_flag = True
        self.compact = ''
        self.resume = previous['session'] if previous else str(uuid4())
        self.after_planner = None
        self.previous = previous
        self.seed = kwargs.get('native_history')
        self.folder = folder
        self.prompts = []
        self.images_received = []
        directory = self.home / '.gemini/antigravity-cli/conversations'
        directory.mkdir(parents=True, exist_ok=True)
        self.db = directory / (self.resume + '.db')
        if previous:
            assert self.db.is_file()
        else:
            with closing(sqlite3.connect(self.db)) as db, db:
                db.executescript('PRAGMA user_version=1;CREATE TABLE trajectory_meta(trajectory_id TEXT, cascade_id TEXT);'
                    'CREATE TABLE steps(idx INTEGER PRIMARY KEY,step_type INTEGER,status INTEGER,metadata BLOB,'
                    'step_payload BLOB,step_format INTEGER DEFAULT 0);')
                db.execute('INSERT INTO trajectory_meta VALUES(?,?)', (str(uuid4()), self.resume))
                db.execute("INSERT INTO steps VALUES(0,14,3,NULL,?,0)", (b'prefix',))
        (self.home / 'fake-token').write_text('合成登录状态')

    def ask(self, prompt, until, cancelled, *, before_write, **options):
        """模拟仅一次用户提交。@param prompt,until,cancelled,before_write,options 原生调用参数。@return 模型答复。"""
        self.prompts.append(prompt)
        self.images_received.append(list(options.get('images') or ()))
        before_write()
        with closing(sqlite3.connect(self.db)) as db, db:
            step = db.execute('SELECT max(idx)+1 FROM steps').fetchone()[0]
            db.execute('INSERT INTO steps VALUES(?,15,3,NULL,?,0)', (step, b'planner'))
            answer = dict(session=self.resume, step=step, user_step=step - 1, text='合成输出', usage={}, worker_id='synthetic')
            if prompt == '读取' or prompt.startswith('读取\n\n'):
                db.execute('INSERT INTO steps VALUES(?,132,1,NULL,?,0)', (step + 1, b'pending'))
                self.after_planner = step
                self.caller = SimpleNamespace(batch={'step': step, 'session': self.resume, 'calls': [CALL],
                    'planner_sha256': hashlib.sha256(b'planner').hexdigest(), 'results': None})
                answer.update(calls=[CALL], text='')
            return answer

    def alive(self):
        """返回进程模拟状态。@return 存活标志。"""
        return self.alive_flag

    def resume_tools(self, results, until, cancelled, *, on_delivered, **options):
        """模拟原进程领取一批回执。@param results,until,cancelled,on_delivered,options 续轮参数。@return 合成答复。"""
        assert results == [REPLY['parts'][0]['functionResponse']]
        return self.ask('继续', until, cancelled, before_write=on_delivered)

    def close(self):
        """标记进程退出。@return 无。"""
        self.alive_flag = False


class CheckpointTests(TestCase):
    """验证真实监督器、SQLite 副本和环境清理之间的接续协议。"""

    def setUp(self):
        """启动隔离监督器和无网络原生替身。@return 无。"""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.actors = []
        self.events = Queue()
        self.revision = 'e' * 64
        self.session = 'd' * 64
        self.enterContext(patch.object(tui_supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}))
        self.enterContext(patch.object(tui_supervisor, 'ImagePool'))
        self.enterContext(patch.object(tui_supervisor, 'Output'))
        self.enterContext(patch.object(tui_supervisor.token_relay, 'TokenRelay', return_value=None))
        self.enterContext(patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 0.02))

        def create(*args, **kw):
            actor = FixtureActor(*args, **kw)
            self.actors.append(actor)
            return actor

        self.enterContext(patch.object(interactive, 'Conversation', side_effect=create))
        self._start(1)

    def _start(self, generation):
        self.owner = tui_supervisor.TuiSupervisor(dict(
            account_id=14, environment_id='1' * 32, environment_generation=generation,
            source_sha256=interactive.SOURCE_SHA, memory_mib=0, proxy_url='', max_workers=2,
            work_root=str(self.root / 'work'), binary_path=str(self.root / 'binary'),
            session_root=str(self.root / 'runtime/native/agy-tui-sessions' / self.revision)))
        self.owner.revision = self.revision
        self.owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
        self.owner.emit = lambda kind, req=None, **kw: self.events.put((kind, req, kw))
        self.addCleanup(self.owner.close)

    def _submission(self, contents, *, messages=False, tools=False, fork=False, token=3, client_cwd=None, extension=None):
        now = time.time_ns() // 1_000_000
        ident = str(uuid4())
        raw = dict(schema_version=1, type='submit', request_id=ident, api_token_id=token,
                   **{k: self.owner.config[k] for k in ('account_id', 'environment_id', 'environment_generation')},
                   credential_snapshot=dict(account_id=14, credential_generation=1, access_token='synthetic',
                       expires_at=now + 600000, email='synthetic@example.test'), deadline_unix_ms=now + 10000,
                   model='gemini-3-flash', native_model='MODEL_GEMINI_3_FLASH', client_session=self.session,
                   messages_history=messages, tui_history_fork=fork, capture_enabled=False,
                   **({'client_cwd': client_cwd} if client_cwd is not None else {}),
                   body={'contents': deepcopy(contents), **({'tools': [{'functionDeclarations': [TOOL]}]} if tools else {})})
        if extension is not None:
            raw.update(client_extension_offset=extension, system_prompt_policy=system_prompt.default_policy())
        return raw

    def _send(self, contents, *, rejected=False, **options):
        raw = self._submission(contents, **options)
        ident = raw['request_id']
        self.owner.submit(raw)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == ident and kind in ('job_finalized', 'rejected'):
                if rejected:
                    self.assertEqual(kind, 'rejected', data)
                    return data
                self.assertEqual(data.get('status'), 'completed', data)
                return data.get('tui_diagnostic', {})

    def _upgrade(self, *, keep=True):
        self.owner.close()
        runtime = SimpleNamespace(_root=lambda row: self.root)
        clear_work_copies(runtime, {'generation': 1}, upgrade=keep)
        self.assertFalse(list(self.root.rglob('fake-token')))
        if keep:
            clear_work_copies(runtime, {'generation': 1}, keep_upgrade=True)
            self.assertTrue(list(self.root.rglob('upgrade.db')))
        self._start(2)

    def test_client_extension_requires_verified_user_position(self):
        """拒绝越界、工具行、顶层系统段及传错来源的恢复位置。@return 无。"""
        row = {'role': 'user', 'parts': [{'text': '首问'}, {'text': EXTENSION}, {'text': HOOK}]}
        for offset in (False, 0, -1, 3, 4, '2'):
            with self.subTest(offset=offset), self.assertRaisesRegex(InputError, 'invalid_system_prompt_policy'):
                self._send([row], messages=True, extension=offset)
        for item, messages in [(row, False), (REPLY, True), (ANSWER, True),
                               ({'role': 'user', 'parts': [{'text': '首问'}, {'text': '普通正文'}]}, True)]:
            with self.assertRaisesRegex(InputError, 'invalid_system_prompt_policy'):
                self._send([item], messages=messages, extension=1)
        raw = self._submission([row], messages=True, extension=1)
        raw['body']['systemInstruction'] = {'parts': [{'text': '顶层'}]}
        with self.assertRaisesRegex(InputError, 'invalid_system_prompt_policy'):
            self.owner.submit(raw)
        self.assertFalse(self.actors)
        row['parts'].append({'text': EXTENSION.replace('exact-Skill', 'extra-Skill')})
        value = self._submission([row], messages=True)
        recovered = tui_supervisor._client_extension(value, 1)
        self.assertEqual(recovered.count('exact-Skill'), 1)
        self.assertEqual(recovered.count('extra-Skill'), 1)
        self.assertNotIn('UserPromptSubmit', recovered)
        # 客户端主动压缩后，原来的首轮可能替换为摘要，扩展块随接下来的问题重新出现。
        value = self._submission([QUESTION, ANSWER, row], messages=True)
        self.assertEqual(tui_supervisor._client_extension(value, 2), recovered)
        for offset in (1, 5, 6):
            with self.assertRaisesRegex(InputError, 'invalid_system_prompt_policy'):
                tui_supervisor._client_extension(value, offset)

    def test_client_extension_recovery_once_after_checkpoint(self):
        """热进程和换代恢复只补注压缩越过的会话扩展，独立 Hook 保持在原轮。@return 无。"""
        first = {'role': 'user', 'parts': [{'text': '首问'}, {'text': EXTENSION}, {'text': HOOK}]}
        second = {'role': 'user', 'parts': [{'text': '追问'}, {'text': HOOK.replace('第一轮', '第二轮')}]}
        ask = FixtureActor.ask

        def compact(actor, prompt, *args, **kwargs):
            """模拟原厂在第一次回答前完成一次压缩。@param actor,prompt,args,kwargs 问题。@return 实际坐标。"""
            answer = ask(actor, prompt, *args, **kwargs)
            if prompt.startswith('首问'):
                answer['checkpoint_step'] = answer['step']
            return answer

        with (patch.object(system_prompt, '_rule', return_value=({}, 'a' * 64)),
              patch.object(FixtureActor, 'ask', compact)):
            for upgrade in [False, True]:
                self.session = uuid4().hex * 2
                self._send([first], messages=True, extension=1)
                self.assertEqual(self.actors[-1].prompts[-1], '首问' + EXTENSION + HOOK)
                if upgrade:
                    self._upgrade()
                result = self._send([first, ANSWER, second], messages=True, extension=1)
                if upgrade:
                    self.assertEqual(result.get('checkpoint_resume'), 'upgrade')
                self.assertEqual(self.actors[-1].prompts[-1], '追问' + HOOK.replace('第一轮', '第二轮') + EXTENSION)
                self._send([first, ANSWER, second, ANSWER, QUESTION], messages=True, extension=1)
                self.assertEqual(self.actors[-1].prompts[-1], '继续')

    def test_steering_alias_is_exact_and_survives_fork(self):
        """追问的临时引导仅影响比对，主目录及分叉都允许下轮恢复。@return 无。"""
        old = [{'role': 'user', 'parts': [{'text': '另一份前文'}]}, ANSWER]
        steer = {'role': 'user', 'parts': [{'text': '继续'}, {'text': STEER}]}
        self._send([steer])
        self._send([QUESTION, ANSWER, steer])
        self.assertEqual(len(self.actors), 1)
        self._send([*old, steer], fork=True)
        actor = self.actors[-1]
        public = [*old, QUESTION, ANSWER]
        self._send([*public, steer])
        self._send([*public, QUESTION, ANSWER, QUESTION])
        self.assertIs(self.actors[-1], actor)
        self.assertEqual(len(self.actors), 2)
        changed = deepcopy(public)
        changed[0]['parts'][0]['text'] = '改写'
        self.assertEqual(self._send([*changed, steer], rejected=True)['code'], 'agy_tui_history_mismatch')
        self.assertIsNone(tui_supervisor._astrbot_history_key(
            [{'role': 'user', 'parts': [{'text': '继续'}, {'text': STEER + '改写'}]}], ANSWER))

    def test_upgrade_reuses_only_proven_prefix(self):
        """同内核升级仅在同令牌且历史匹配时复用已完成原生库。@return 无。"""
        self._send([QUESTION])
        original = self.actors[-1]
        self._upgrade()
        self._send([QUESTION, ANSWER, QUESTION], token=7)
        self.assertIsNotNone(self.actors[-1].seed)
        result = self._send([QUESTION, ANSWER, QUESTION])
        self.assertEqual(result['checkpoint_resume'], 'upgrade')
        self.assertIsNone(self.actors[-1].seed)
        self.assertEqual(original.resume, self.actors[-1].resume)
        self.assertNotEqual(original.folder, self.actors[-1].folder)

    def test_upgrade_fork_and_steering(self):
        """旧代分叉索引仍能定位省略固定临时提醒的完整历史。@return 无。"""
        self._send([QUESTION])
        head = [{'role': 'user', 'parts': [{'text': '分叉'}]}, ANSWER]
        self._send([*head, {'role': 'user', 'parts': [{'text': '继续'}, {'text': STEER}]}], fork=True)
        old = self.actors[-1].resume
        self._upgrade()
        result = self._send([*head, QUESTION, ANSWER, QUESTION])
        self.assertEqual(result.get('checkpoint_resume'), 'upgrade')
        self.assertEqual(old, self.actors[-1].resume)

    def test_changed_history_cannot_reuse_upgrade(self):
        """换代后的非等价历史须以客户端完整内容另建对话。@return 无。"""
        self._send([QUESTION])
        old = self.actors[-1].resume
        self._upgrade()
        result = self._send([QUESTION, {'role': 'model', 'parts': [{'text': '改动'}]}, QUESTION])
        self.assertNotIn('checkpoint_resume', result)
        self.assertIsNotNone(self.actors[-1].seed)
        self.assertNotEqual(old, self.actors[-1].resume)

    def test_upgrade_does_not_follow_symlink(self):
        """拒绝把链接指向的外部文件当作对话库交接。@return 无。"""
        self._send([QUESTION])
        self.owner.close()
        original = self.actors[-1].db
        elsewhere = self.root / 'unrelated'
        original.rename(elsewhere)
        original.symlink_to(elsewhere)
        clear_work_copies(SimpleNamespace(_root=lambda row: self.root), {'generation': 1}, upgrade=True)
        self.assertFalse(list(self.root.rglob('upgrade.db')))
        self.assertTrue(elsewhere.is_file())

    def test_upgrade_ignores_malformed_coordinates(self):
        """校验原生坐标、代次和修订先于读取任何会话库。@return 无。"""
        self._send([QUESTION])
        self._upgrade()
        path, = self.root.rglob('session.json')
        point = json.loads(path.read_bytes())['restart']
        for key, bad in [('session', '../bad'), ('workspace', '/tmp'), ('step', True), ('generation', 0),
                         ('origin', 'b' * 64), ('revision', 'f' * 64)]:
            with self.subTest(key=key):
                self.assertFalse(tui_supervisor._valid_restart(
                    {**point, key: bad}, point['origin'], self.revision, 1))

    def _park(self, history=()):
        head = [*history, {'role': 'user', 'parts': [{'text': '读取'}]}]
        result = self._send(head, messages=True, tools=True)
        self.assertEqual(result['tool_park_reason'], 'hot_wait')
        return [*head, {'role': 'model', 'parts': [{'functionCall': CALL}]}, REPLY]

    def _finish(self, pending, reason):
        bad = deepcopy(pending)
        bad[-1]['parts'][0]['functionResponse']['id'] = 'other'
        with self.assertRaises(InputError):
            self._send(bad, tools=True, messages=True)
        result = self._send(pending, tools=True, messages=True)
        self.assertEqual(result.get('checkpoint_resume'), reason, result)
        actor = self.actors[-1]
        self.assertIsNone(actor.seed)
        with closing(sqlite3.connect(actor.db)) as db:
            steps = db.execute('SELECT step_type,status,step_payload FROM steps ORDER BY idx').fetchall()
        self.assertEqual(steps[0][2], b'prefix')
        self.assertEqual([row[0] for row in steps], [14, 15, 14, 15])
        self.assertEqual(sum('唯一交付'.encode() in row[2] for row in steps), 1)
        self.assertTrue(all(row[1] == 3 for row in steps))
        with self.assertRaises(InputError):
            self._send(pending, tools=True, messages=True)

    def test_parked_tool(self):
        """根目录和冷导入工作区均按原路径接回唯一结果。@return 无。"""
        for history in ([], [QUESTION, ANSWER]):
            with self.subTest(imported=bool(history)):
                self.session = uuid4().hex * 2
                pending = self._park(history)
                original = self.actors[-1]
                self._finish(pending, 'parked_tool')
                self.assertEqual(self.actors[-1].db, original.db)
                self.assertEqual(original.folder.parent.name == 'workspaces', bool(history))
                self.assertFalse(list(original.db.parent.glob('*.tmp')))

    def test_gemini_non_messages_parked_tool_resumes_with_business_json_and_idless_bypass_sig(self):
        """核对 Gemini 原生入口（messages_history=False）工具轮支持 150s 自动停放、停放恢复不误解析业务 JSON result、且兼容无 ID + 占位签名恢复及跨代升级。@return 无。"""
        for mode in ('direct', 'idless_bypass', 'upgrade'):
            with self.subTest(mode=mode):
                self.session = uuid4().hex * 2
                head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
                parked_result = self._send(head, messages=False, tools=True)
                self.assertEqual(parked_result['tool_park_reason'], 'hot_wait')
                original = self.actors[-1]

                # 构造含 Claude 媒体相似结构但属于 Gemini 业务数据的 response.result，
                # 验证 _resume_checkpoint 使用 messages=False 不会误当 Claude 媒体块抛错。
                gemini_reply = {
                    'role': 'user',
                    'parts': [{
                        'functionResponse': {
                            'id': CALL['id'],
                            'name': CALL['name'],
                            'response': {
                                'result': [
                                    {
                                        'type': 'image',
                                        'source': {
                                            'type': 'base64',
                                            'media_type': 'application/octet-stream',
                                            'data': 'not-a-claude-media-block',
                                        },
                                    },
                                ],
                            },
                        },
                    }],
                }
                model_call = {'functionCall': deepcopy(CALL)}
                if mode == 'idless_bypass':
                    del model_call['functionCall']['id']
                    model_call['thoughtSignature'] = 'context_engineering_is_the_way_to_go'
                    del gemini_reply['parts'][0]['functionResponse']['id']
                pending = [*head, {'role': 'model', 'parts': [model_call]}, gemini_reply]

                if mode == 'upgrade':
                    self._upgrade()
                resumed = self._send(pending, messages=False, tools=True)
                expected_reason = 'upgrade_tool' if mode == 'upgrade' else 'parked_tool'
                self.assertEqual(resumed.get('checkpoint_resume'), expected_reason, resumed)
                self.assertIsNone(self.actors[-1].seed)
                if mode != 'upgrade':
                    self.assertEqual(self.actors[-1].db, original.db)
                with closing(sqlite3.connect(self.actors[-1].db)) as db:
                    steps = db.execute('SELECT step_type,status,step_payload FROM steps ORDER BY idx').fetchall()
                self.assertEqual([row[0] for row in steps], [14, 15, 14, 15])
                self.assertTrue(any(b'not-a-claude-media-block' in row[2] for row in steps))
                # 确认停放恢复后防重依然生效，重复重放同一回填必须被拒。
                with self.assertRaises(InputError):
                    self._send(pending, messages=False, tools=True)

        # P1-2 & Round2 P1-1：同时覆盖主工作区与 history_fork=True 分叉工作区中的连续无 ID 工具轮停放重启恢复。
        for forked_workspace in (False, True):
            with self.subTest(forked_workspace=forked_workspace):
                self.session = uuid4().hex * 2
                prior_call_with_id = {'id': 'call-prior-1', 'name': 'Read', 'args': {'path': 'a.txt'}}
                prior_reply_with_id = {'id': 'call-prior-1', 'name': 'Read', 'response': {'text': 'first'}}
                chained_head = [
                    {'role': 'user', 'parts': [{'text': '先读 a 再读 b'}]},
                    {'role': 'model', 'parts': [{'functionCall': prior_call_with_id}]},
                    {'role': 'user', 'parts': [{'functionResponse': prior_reply_with_id}]},
                    {'role': 'model', 'parts': [{'text': '已读取 a'}]},
                    {'role': 'user', 'parts': [{'text': '读取'}]},
                ]
                parked_chain = self._send(chained_head, messages=False, tools=True, fork=forked_workspace)
                self.assertEqual(parked_chain['tool_park_reason'], 'hot_wait')
                original_chain = self.actors[-1]
                # 重启后网关无内存 runtime_contents：剥离第 1 批与第 2 批全部 id 并注入占位签名，
                # 验证 _history_workspace 通过 gemini_park_key 路由回原分叉工作区并命中 parked_tool 检查点。
                restarted_pending = [
                    {'parts': [{'text': '先读 a 再读 b'}]},
                    {'role': 'model', 'parts': [{
                        'functionCall': {'name': 'Read', 'args': {'path': 'a.txt'}},
                        'thoughtSignature': 'context_engineering_is_the_way_to_go',
                    }]},
                    {'role': 'user', 'parts': [{'functionResponse': {'name': 'Read', 'response': {'text': 'first'}}}]},
                    {'role': 'model', 'parts': [{'text': '已读取 a'}]},
                    {'role': 'user', 'parts': [{'text': '读取'}]},
                    {'role': 'model', 'parts': [{
                        'functionCall': {'name': CALL['name'], 'args': deepcopy(CALL['args'])},
                        'thoughtSignature': 'skip_thought_signature_validator',
                    }]},
                    {'role': 'user', 'parts': [{'functionResponse': {'name': CALL['name'], 'response': {'text': 'second'}}}]},
                ]
                resumed_chain = self._send(restarted_pending, messages=False, tools=True)
                self.assertEqual(resumed_chain.get('checkpoint_resume'), 'parked_tool', resumed_chain)
                self.assertEqual(self.actors[-1].db, original_chain.db)
                self.assertIsNone(self.actors[-1].seed)

        # P2-1：V2 实际入口对 mode='ANY' 与内置工具忽略应经 request_accepted.parameter_policy 透传降级诊断。
        self.session = uuid4().hex * 2
        raw_compat = self._submission([QUESTION], messages=False)
        raw_compat['body'] = {
            'contents': [QUESTION],
            'tools': [{'googleSearch': {}}, {'functionDeclarations': [TOOL]}],
            'toolConfig': {'functionCallingConfig': {'mode': 'ANY', 'allowedFunctionNames': ['Read']}},
        }
        compat_id = raw_compat['request_id']
        self.owner.submit(raw_compat)
        accepted_policies = []
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req != compat_id:
                continue
            if kind == 'native_event' and data.get('event', {}).get('type') == 'request_accepted':
                accepted_policies.extend(data['event'].get('parameter_policy', []))
            if kind == 'job_finalized':
                self.assertEqual(data.get('status'), 'completed', data)
                break
        self.assertIn({'field': 'toolConfig.functionCallingConfig.mode', 'policy': 'downgraded_any_to_auto'}, accepted_policies)
        self.assertIn({'field': 'tools.googleSearch', 'policy': 'ignored_builtin_tool'}, accepted_policies)

    def test_unusable_parked_copy_preserves_original(self):
        """恢复副本附图能力不足时，冷导入保留原目录、原计划及附属文件。@return 无。"""
        pending = deepcopy(self._park([QUESTION, ANSWER]))
        pending[-1]['parts'][0]['functionResponse']['response']['result'] = [
            {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data':
                'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='}}]
        original = self.actors[-1]
        before = original.db.read_bytes()
        with patch.object(interactive, 'CURRENT_IMAGES', False):
            result = self._send(pending, messages=True, tools=True)
        self.assertNotIn('checkpoint_resume', result)
        self.assertIsNotNone(self.actors[-1].seed)
        self.assertNotEqual(original.folder, self.actors[-1].folder)
        self.assertEqual(original.db.read_bytes(), before)
        self.assertEqual(list(original.db.parent.iterdir()), [original.db])

    def test_tool_handoff_during_auto_park(self):
        """覆盖暂存前后进入停放的两种顺序，原批次只在恢复后交付一次。@return 无。"""
        for elapsed, staged in ((149.9, True), (150, False), (150, True), (150.1, False)):
            with self.subTest(elapsed=elapsed, staged=staged):
                self.session = uuid4().hex * 2
                self._race_park(elapsed, staged)

    def test_client_extension_after_tool_checkpoint(self):
        """工具等待期间发生压缩，唯一交付的结果仅携带首轮稳定扩展。@return 无。"""
        ask, resume = FixtureActor.ask, FixtureActor.resume_tools
        delivered = []

        def compact(actor, prompt, *args, **kwargs):
            """模拟工具调用之前完成压缩。@param actor,prompt,args,kwargs 调用方参数。@return 原生响应。"""
            reply = ask(actor, prompt, *args, **kwargs)
            if reply.get('calls'):
                reply['checkpoint_step'] = reply['step']
            return reply

        def record(actor, results, *args, **kwargs):
            """记录内部提醒并验证原公开结果。@param actor,results,args,kwargs 回填参数。@return 原生响应。"""
            public = deepcopy(results)
            delivered.append(public[-1].pop('tool_reminder', None))
            return resume(actor, public, *args, **kwargs)

        with (patch.object(system_prompt, '_rule', return_value=({}, 'a' * 64)),
              patch.object(FixtureActor, 'ask', compact), patch.object(FixtureActor, 'resume_tools', record)):
            self._race_park(149.9, True, extension=1)
        self.assertEqual(delivered, [EXTENSION.lstrip()])

    def _race_park(self, elapsed, staged, extension=None):
        owner = self.owner
        clock = Mock(wraps=time)
        start = time.monotonic()
        clock.monotonic.return_value = start
        hot = elapsed < 150
        closing, release = Event(), Event()
        close = FixtureActor.close
        pending_actor = None

        def hold_close(actor):
            if actor is pending_actor:
                closing.set()
                self.assertTrue(release.wait(5))
            close(actor)

        head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
        if extension:
            head[0]['parts'].extend([{'text': EXTENSION}, {'text': HOOK}])
        pending = [*head, {'role': 'model', 'parts': [{'functionCall': CALL}]}, REPLY]
        parent = self._submission(head, tools=True, messages=True, extension=extension)
        source = parent['request_id']
        child = self._submission(pending, tools=True, messages=True, extension=extension)
        child.update(previous_tool_attempt=source, previous_tool_revision=self.revision,
                     credential_snapshot=deepcopy(parent['credential_snapshot']))
        control = dict(request_id=str(uuid4()), previous_request_id=source, api_token_id=3,
                       body=deepcopy(child['body']))
        # 在发布待回填事件的同一把可重入锁内暂存，避免靠线程调度或 sleep 猜测临界位置。
        emit = owner.emit

        def on_event(kind, req=None, **data):
            nonlocal pending_actor
            emit(kind, req, **data)
            if data.get('event', {}).get('native_tool_pending'):
                pending_actor = self.actors[-1]
                if staged:
                    clock.monotonic.return_value = start + 149.9
                    owner.finish_tools(control, Event())
                if hot:
                    owner.submit(child)
                else:
                    clock.monotonic.return_value = start + elapsed

        with (patch.object(FixtureActor, 'close', hold_close), patch.object(owner, 'emit', on_event),
              patch.object(tui_supervisor, 'time', clock), patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 150)):
            try:
                owner.submit(parent)
                if not hot:
                    self.assertTrue(closing.wait(5))
                    if not staged:
                        owner.finish_tools(control, Event())
                    with self.assertRaisesRegex(InputError, 'agy_tui_tool_parking'):
                        owner.submit(child)
                    self.assertNotIn(child['request_id'], owner.jobs)
                    self.assertIsNone(owner.jobs[source].following)
            finally:
                release.set()
            with owner.condition:
                self.assertTrue(owner.condition.wait_for(lambda: source in owner.finished, timeout=5))
                if hot:
                    self.assertTrue(owner.condition.wait_for(lambda: child['request_id'] in owner.finished, timeout=5))
        events = []
        while not self.events.empty():
            events.append(self.events.get_nowait())
        response, = [(kind, data.get('code')) for kind, req, data in events if req == control['request_id']]
        self.assertEqual(response, ('tools_finished', None) if staged else ('control_error', 'tool_completion_pending'))
        proof, = [data for kind, req, data in events if req == source and kind == 'job_finalized']
        if hot:
            self.assertNotIn('history_closed', proof)
            emitted = [data['event']['type'] for kind, req, data in events
                       if req == child['request_id'] and kind == 'native_event']
            self.assertEqual(emitted.count('tool_results_delivered'), 1)
            self.assertEqual(emitted.count('completed'), 1)
            return
        self.assertFalse(any(req == child['request_id'] for _, req, _ in events))
        self.assertEqual(proof['history_closed']['request_id'], source)
        self.assertEqual(proof['tui_diagnostic']['tool_park_reason'], 'hot_wait')
        self._finish(pending, 'parked_tool')

    def test_parked_tool_after_upgrade(self):
        """跨代停放仍须核验原批次，再从隔离副本接续。@return 无。"""
        pending = self._park()
        self._upgrade()
        self._finish(pending, 'upgrade_tool')

    def test_expired_parked_tool_after_upgrade(self):
        """换代不能让停放过期的旧批次重新进入执行。@return 无。"""
        pending = self._park()
        self._upgrade()
        path, = self.root.rglob('session.json')
        saved = json.loads(path.read_bytes())
        saved['parked_tool']['expires_at_ms'] = 0
        atomic_json(path, saved)
        with self.assertRaisesRegex(InputError, 'gemini_pending_results_mismatch'):
            self._send(pending, tools=True, messages=True)
        self.assertEqual(len(self.actors), 1)

    def test_drift_and_normal_stop_fall_back(self):
        """末步变化放弃快照。普通停机继续移除原生库。@return 无。"""
        pending = self._park()
        with closing(sqlite3.connect(self.actors[-1].db)) as db, db:
            db.execute('UPDATE steps SET status=3 WHERE step_type=132')
        result = self._send(pending, tools=True, messages=True)
        self.assertNotIn('checkpoint_resume', result)
        self.assertIsNotNone(self.actors[-1].seed)
        self._upgrade(keep=False)
        self.assertFalse(list(self.root.rglob('upgrade.db')))

    def test_replaced_plan_requires_history(self):
        """同一坐标上的计划被改写时不采用对话副本。@return 无。"""
        pending = self._park()
        with closing(sqlite3.connect(self.actors[-1].db)) as db, db:
            db.execute('UPDATE steps SET step_payload=? WHERE step_type=15', (b'changed',))
        result = self._send(pending, tools=True, messages=True)
        self.assertNotIn('checkpoint_resume', result)
        self.assertIsNotNone(self.actors[-1].seed)

    def test_upgrade_reuses_checkpoint_across_revision_and_consecutive_generations(self):
        """同 1.5.20 二进制改 Python 内核修订及空闲连续升代时，仍可复用已封存的 upgrade.db。@return 无。"""
        self._send([QUESTION])
        original = self.actors[-1]
        self.owner.close()
        runtime = SimpleNamespace(_root=lambda row: self.root)
        # 第 1 次升级（gen 1 -> 2，换 Python adapter_revision），会话保持空闲
        clear_work_copies(runtime, {'generation': 1}, upgrade=True)
        clear_work_copies(runtime, {'generation': 1}, keep_upgrade=True)
        # 第 2 次升级（gen 2 -> 3，再换一次修订），前次交接的 upgrade.db 须继续保留
        clear_work_copies(runtime, {'generation': 2}, upgrade=True)
        self.revision = 'c' * 64
        self._start(3)
        result = self._send([QUESTION, ANSWER, QUESTION])
        self.assertEqual(result.get('checkpoint_resume'), 'upgrade')
        self.assertIsNone(self.actors[-1].seed)
        self.assertEqual(original.resume, self.actors[-1].resume)

        # 负向：若旧检查点记录了不同的原厂二进制 source_sha256，必须回退冷导入
        self.owner.close()
        clear_work_copies(runtime, {'generation': 3}, upgrade=True)
        new_rev_sf = next((self.root / 'runtime/native/agy-tui-sessions' / self.revision).glob('*/session.json'))
        saved = json.loads(new_rev_sf.read_bytes())
        saved['restart']['source_sha256'] = '0' * 64
        atomic_json(new_rev_sf, saved)
        self.revision = 'b' * 64
        self._start(4)
        fallback = self._send([QUESTION, ANSWER, QUESTION, ANSWER, QUESTION])
        self.assertNotIn('checkpoint_resume', fallback)
        self.assertIsNotNone(self.actors[-1].seed)

    def test_parked_tool_resume_handles_internal_tools_images_and_no_duplicate_reminder(self):
        """停放恢复兼容同批已完成内置工具与工具截图，且不重复注入已落盘的账号提醒。@return 无。"""
        from agy_runtime import system_prompt, tui_native_history

        # 1. 同批存在已完成的内置工具（read_resource，status=3）时仍可复用原原生库前缀
        pending = self._park()
        internal_call = tui_native_history._message(
            (1, 'internal-1'),
            (2, 'read_resource'),
            (3, json.dumps({'ServerName': 'flowercaller', 'Uri': 'schema://demo'})),
        )
        internal_meta = tui_native_history._message((4, internal_call))
        with closing(sqlite3.connect(self.actors[-1].db)) as db, db:
            next_idx = db.execute('SELECT max(idx)+1 FROM steps').fetchone()[0]
            db.execute('INSERT INTO steps VALUES(?,132,3,?,?,0)', (next_idx, internal_meta, b'done'))
        # 停放工具结果同时带 1x1 PNG 截图
        png = (
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )
        pending_with_img = deepcopy(pending)
        pending_with_img[-1]['parts'][0]['functionResponse']['response'] = {
            'result': [
                {'type': 'text', 'text': '截图完成'},
                {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': png}},
            ]
        }
        result = self._send(pending_with_img, tools=True, messages=True)
        self.assertEqual(result.get('checkpoint_resume'), 'parked_tool')
        self.assertIsNone(self.actors[-1].seed)
        self.assertEqual(len(self.actors[-1].images_received[-1]), 1)
        self.assertEqual(self.actors[-1].images_received[-1][0]['mimeType'], 'image/png')

        # 2. 启用 user_reminder 进度提醒的会话经升级恢复时，不再把 <system-reminder> 重复拼到用户问题末尾
        self.session = uuid4().hex * 2
        policy = {
            'schema_version': 1, 'enabled': False, 'rule_version': system_prompt.RULE_VERSION,
            'progress_prompt': 'user_reminder', 'use_native_defaults': True,
        }
        fake_rule = ({}, 'a' * 64)
        with patch.object(system_prompt, '_rule', return_value=fake_rule):
            first = self._submission([QUESTION], messages=True)
            first['system_prompt_policy'] = policy
            self.owner.submit(first)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == first['request_id'] and kind == 'job_finalized':
                    self.assertEqual(data.get('status'), 'completed')
                    break
            self.assertIn('<system-reminder>', self.actors[-1].prompts[-1])
            self._upgrade()
            second = self._submission([QUESTION, ANSWER, QUESTION], messages=True)
            second['system_prompt_policy'] = policy
            self.owner.submit(second)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == second['request_id'] and kind == 'job_finalized':
                    self.assertEqual(data.get('status'), 'completed')
                    self.assertEqual(data.get('tui_diagnostic', {}).get('checkpoint_resume'), 'upgrade')
                    break
            self.assertNotIn('<system-reminder>', self.actors[-1].prompts[-1])

    def test_non_park_follow_exit_seals_closing_and_abandoned_emits_rejected(self):
        """非停放退出（进程意外退出）出锁前封口拒绝新挂载，遗弃跟随轮兜底发写前拒绝而非裸终态。@return 无。"""
        owner = self.owner
        closing, release = Event(), Event()
        close = FixtureActor.close
        pending_actor = None

        def hold_close(actor):
            if actor is pending_actor:
                closing.set()
                self.assertTrue(release.wait(5))
            close(actor)

        head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
        pending = [*head, {'role': 'model', 'parts': [{'functionCall': CALL}]}, REPLY]
        parent = self._submission(head, tools=True, messages=True)
        source = parent['request_id']
        child = self._submission(pending, tools=True, messages=True)
        child.update(previous_tool_attempt=source, previous_tool_revision=self.revision,
                     credential_snapshot=deepcopy(parent['credential_snapshot']))
        control = dict(request_id=str(uuid4()), previous_request_id=source, api_token_id=3,
                       body=deepcopy(child['body']))
        emit = owner.emit

        def on_event(kind, req=None, **data):
            nonlocal pending_actor
            emit(kind, req, **data)
            if data.get('event', {}).get('native_tool_pending'):
                pending_actor = self.actors[-1]
                owner.finish_tools(control, Event())
                # 模拟进程在 150s 前意外退出（触发非停放异常退出路径）
                pending_actor.alive_flag = False

        with (patch.object(FixtureActor, 'close', hold_close), patch.object(owner, 'emit', on_event),
              patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 150)):
            try:
                owner.submit(parent)
                self.assertTrue(closing.wait(5))
                with self.assertRaisesRegex(InputError, 'agy_tui_history_cancelled'):
                    owner.submit(child)
                # 再模拟遗弃兜底：即便存在未消费的 following，finally 也须发 rejected(before_send=True)
                abandoned_id = str(uuid4())
                with owner.condition:
                    orphan_job = tui_supervisor.TurnJob(
                        3, Event(), {'request_id': abandoned_id, 'credential_snapshot': {'credential_generation': 1}, 'capture_enabled': False},
                        time.monotonic() + 10, None, self.revision,
                    )
                    owner.jobs[abandoned_id] = orphan_job
                    owner.jobs[source].following = orphan_job
            finally:
                release.set()
            with owner.condition:
                self.assertTrue(owner.condition.wait_for(lambda: source in owner.finished, timeout=5))
        events = []
        while not self.events.empty():
            events.append(self.events.get_nowait())
        abandoned_events = [(kind, data) for kind, req, data in events if req == abandoned_id]
        self.assertEqual(len(abandoned_events), 1)
        self.assertEqual(abandoned_events[0][0], 'rejected')
        self.assertTrue(abandoned_events[0][1].get('before_send'))
        self.assertEqual(abandoned_events[0][1].get('code'), 'agy_tui_history_cancelled')

    def test_hot_continuation_whitespace_only_reply_fails_with_tool_history_ready_and_allows_empty_suggestion(self):
        """Messages 与 Gemini 热续轮仅返回空白正文时均在写 ready 检查点前按 unverified_empty_output 失败并签发 tool_history_ready；合法建议轮放行 STOP。@return 无。"""
        owner = self.owner
        head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
        pending = [*head, {'role': 'model', 'parts': [{'functionCall': CALL}]}, REPLY]
        orig_resume = FixtureActor.resume_tools

        def whitespace_resume(actor, results, until, cancelled, *, on_delivered, **options):
            answer = orig_resume(actor, results, until, cancelled, on_delivered=on_delivered, **options)
            answer['text'] = '   \n\t  '
            return answer

        for messages_mode, session_key in ((True, self.session), (False, 'c' * 64)):
            parent = self._submission(head, tools=True, messages=messages_mode)
            parent['client_session'] = session_key
            source = parent['request_id']
            child = self._submission(pending, tools=True, messages=messages_mode)
            child['client_session'] = session_key
            child_id = child['request_id']
            child.update(previous_tool_attempt=source, previous_tool_revision=self.revision,
                         credential_snapshot=deepcopy(parent['credential_snapshot']))
            control = dict(request_id=str(uuid4()), previous_request_id=source, api_token_id=3,
                           body=deepcopy(child['body']))
            emit = owner.emit

            def on_event(kind, req=None, **data):
                emit(kind, req, **data)
                if req == source and data.get('event', {}).get('native_tool_pending'):
                    owner.finish_tools(control, Event())
                    owner.submit(child)

            with (patch.object(FixtureActor, 'resume_tools', whitespace_resume),
                  patch.object(owner, 'emit', on_event),
                  patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 150)):
                owner.submit(parent)
                with owner.condition:
                    self.assertTrue(owner.condition.wait_for(lambda: child_id in owner.finished, timeout=5))

            events = []
            while not self.events.empty():
                events.append(self.events.get_nowait())
            child_events = [(kind, data) for kind, req, data in events if req == child_id]
            native_types = [data['event']['type'] for kind, data in child_events if kind == 'native_event']
            self.assertIn('tool_results_delivered', native_types)
            self.assertNotIn('completed', native_types)
            err_events = [data['event'] for kind, data in child_events
                          if kind == 'native_event' and data['event'].get('type') == 'error']
            self.assertEqual(len(err_events), 1)
            self.assertEqual(err_events[0].get('code'), 'agy_tui_unverified_answer')
            self.assertEqual(err_events[0].get('tui_diagnostic', {}).get('error_code'), 'unverified_empty_output')
            finalized = [data for kind, data in child_events if kind == 'job_finalized']
            self.assertEqual(len(finalized), 1)
            self.assertEqual(finalized[0].get('status'), 'error')
            self.assertTrue(finalized[0].get('tool_history_ready'))
            self.assertFalse(self.actors[-1].alive())
            scope_id = hashlib.sha256(json.dumps([
                owner.config['account_id'], owner.config['environment_id'],
                owner.config['environment_generation'], 3, session_key,
            ]).encode()).hexdigest()
            saved = json.loads((owner.sessions / scope_id / 'session.json').read_text(encoding='utf-8'))
            self.assertEqual(saved.get('phase'), 'empty')
            self.assertTrue(saved.get('tool_recovery_key'))

        # 合法空建议轮（auxiliary='suggestion'）输出纯空白正文仍应补全 finishReason=STOP 并正常收口。
        orig_ask = FixtureActor.ask

        def whitespace_suggestion_ask(actor, prompt, until, cancelled, *, before_write, **options):
            answer = orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
            answer['text'] = '  \n'
            return answer

        suggestion = self._submission(
            [QUESTION, {'role': 'model', 'parts': [{'text': '上一轮回复'}]},
             {'role': 'user', 'parts': [{'text': tui_supervisor.LEGACY_SUGGESTION}]}],
            messages=True, tools=False,
        )
        suggestion.pop('client_session', None)
        suggestion_id = suggestion['request_id']
        with patch.object(FixtureActor, 'ask', whitespace_suggestion_ask):
            owner.submit(suggestion)
            with owner.condition:
                self.assertTrue(owner.condition.wait_for(lambda: suggestion_id in owner.finished, timeout=5))
        s_events = []
        while not self.events.empty():
            s_events.append(self.events.get_nowait())
        s_child = [(kind, data) for kind, req, data in s_events if req == suggestion_id]
        s_final = [data for kind, data in s_child if kind == 'job_finalized']
        self.assertEqual(len(s_final), 1)
        self.assertEqual(s_final[0].get('status'), 'completed')
        s_frames = [
            json.loads(base64.b64decode(data['event']['data']['data_base64']))
            for kind, data in s_child
            if kind == 'native_event' and data['event'].get('type') == 'gemini_response'
        ]
        self.assertTrue(any(
            frame.get('candidates', [{}])[0].get('finishReason') == 'STOP' for frame in s_frames
        ))

    def test_compaction_auxiliary_reuses_shadow_fork_without_tools(self):
        """剥离工具的压缩轮借用原目录，收口后恢复原库和两份转录。@return 无。"""
        self._send([QUESTION], messages=True, tools=True)
        main = self.actors[-1]
        brain = main.home / interactive.TRANSCRIPT / main.resume
        transcript = brain / 'transcript.jsonl'
        full = brain / '.system_generated/logs/transcript_full.jsonl'
        full.parent.mkdir(parents=True)
        transcript.write_bytes('主对话\n'.encode())
        before = main.db.read_bytes(), transcript.read_bytes()
        ask = FixtureActor.ask

        def append(actor, *args, **kwargs):
            self.assertFalse(main.alive())
            self.assertEqual(actor.folder, main.folder)
            self.assertFalse(actor.tools)
            for path in (transcript, full):
                with path.open('ab') as stream:
                    stream.write(b'shadow\n')
            return ask(actor, *args, **kwargs)

        self.enterContext(patch.object(FixtureActor, 'ask', append))
        compaction_prompt = (
            'Your task is to create a detailed summary of the conversation so far.\n'
            'CRITICAL: Respond with TEXT ONLY.'
        )
        raw = self._submission(
            [QUESTION, ANSWER, {'role': 'user', 'parts': [{'text': compaction_prompt}]}],
            messages=True, tools=False,
        )
        raw.pop('client_session')
        raw['shadow_session'] = self.session
        self.owner.submit(raw)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == raw['request_id'] and kind == 'job_finalized':
                self.assertEqual(data.get('status'), 'completed', data)
                self.assertEqual(data.get('tui_diagnostic', {}).get('shadow_fork'), 'exact', data)
                break
        self.assertIsNone(self.actors[-1].seed)
        self.assertEqual(self.actors[-1].resume, self.actors[0].resume)
        self.assertEqual((main.db.read_bytes(), transcript.read_bytes()), before)
        self.assertFalse(full.exists())
        self.assertFalse(list((main.folder / 'shadow').iterdir()))

    def test_partial_compaction_from_here_reuses_shadow_and_up_to_here_isolates(self):
        """2.1.354 局部压缩：Summarize from here 精确复用主库影子，Summarize up to here 按前缀独立隔离不污染主库。@return 无。"""
        self._send([QUESTION], messages=True, tools=True)
        main = self.actors[-1]
        brain = main.home / interactive.TRANSCRIPT / main.resume
        transcript = brain / 'transcript.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_bytes('主对话\n'.encode())
        before = main.db.read_bytes(), transcript.read_bytes()

        # 1) Summarize from here：携带与主会话一致的前文，命中 exact 影子复用、剥离工具且收口后原库无损。
        from_here_prompt = (
            'CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\n'
            'Your task is to create a detailed summary of the RECENT portion of the conversation '
            '— the messages that follow earlier retained context.'
        )
        raw_from = self._submission(
            [QUESTION, ANSWER, {'role': 'user', 'parts': [{'text': from_here_prompt}]}],
            messages=True, tools=False,
        )
        raw_from.pop('client_session')
        raw_from['shadow_session'] = self.session
        self.owner.submit(raw_from)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == raw_from['request_id'] and kind == 'job_finalized':
                self.assertEqual(data.get('status'), 'completed', data)
                self.assertEqual(data.get('tui_diagnostic', {}).get('shadow_fork'), 'exact', data)
                break
        self.assertEqual(self.actors[-1].folder, main.folder)
        self.assertFalse(self.actors[-1].tools)
        self.assertIsNone(self.actors[-1].seed)
        self.assertEqual(self.actors[-1].resume, main.resume)
        self.assertEqual((main.db.read_bytes(), transcript.read_bytes()), before)

        # 2) Summarize up to here：仅携带截断后的早期前缀且与主库末轮不同，须识别为 compaction 并在独立临时目录执行，
        # 不复用包含后续轮次的主库（防止泄漏后续未摘要消息），也不改写主会话检查点。
        up_to_here_prompt = (
            'CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.\n\n'
            'Your task is to create a detailed summary of this conversation. '
            'This summary will be placed at the start of a continuing session; '
            'newer messages that build on this context will follow after your summary.'
        )
        early_question = {'role': 'user', 'parts': [{'text': '更早一轮提问'}]}
        early_answer = {'role': 'model', 'parts': [{'text': '更早一轮独立回复正文'}]}
        raw_up = self._submission(
            [early_question, early_answer, {'role': 'user', 'parts': [{'text': up_to_here_prompt}]}],
            messages=True, tools=False,
        )
        raw_up.pop('client_session')
        raw_up['shadow_session'] = self.session
        self.owner.submit(raw_up)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == raw_up['request_id'] and kind == 'job_finalized':
                self.assertEqual(data.get('status'), 'completed', data)
                self.assertIsNone(data.get('tui_diagnostic', {}).get('shadow_fork'), data)
                break
        self.assertNotEqual(self.actors[-1].folder, main.folder)
        self.assertFalse(self.actors[-1].tools)
        self.assertEqual((main.db.read_bytes(), transcript.read_bytes()), before)

    def test_shadow_crash_recovers_before_next_access(self):
        """影子退出前崩溃后，下一次读取先还原原生检查点并移除遗留凭据。@return 无。"""
        self._send([QUESTION], messages=True)
        main = self.actors[-1]
        self.owner.close()
        self._start(1)
        transcript = main.home / interactive.TRANSCRIPT / main.resume / 'transcript.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_bytes(b'main\n')
        folder, _ = tui_supervisor._clone_shadow_checkpoint(dict(
            folder=main.folder, source_root=main.folder, source_db=main.db, session=main.resume, step=1))
        self.assertEqual(folder, main.folder)
        main.db.write_bytes(b'interrupted')
        transcript.write_bytes(b'main\nshadow\n')
        token = main.home / interactive.TOKEN_PATH
        token.write_bytes(b'shadow')
        self._send([QUESTION], messages=True)
        self.assertEqual(self.actors[-1].previous['step'], 1)
        self.assertEqual(self.actors[-1].resume, main.resume)
        self.assertEqual(transcript.read_bytes(), b'main\n')
        self.assertFalse(token.exists())
        self.assertFalse(list((main.folder / 'shadow').iterdir()))
        self.assertEqual(self.actors[-1].db, main.db)

    def test_shadow_backup_cleans_161_chunks_compact_transcript_and_rejects_symlinks(self):
        """AGY 1.6.1 影子恢复须还原紧凑/完整双转录并清空 logs/chunks/，防分片复活旧步骤且严拦符号链接越界。@return 无。"""
        self._send([QUESTION], messages=True)
        main = self.actors[-1]
        self.owner.close()
        self._start(1)
        brain = main.home / interactive.TRANSCRIPT / main.resume
        logs = brain / '.system_generated/logs'
        compact = logs / 'transcript.jsonl'
        full = logs / 'transcript_full.jsonl'
        chunks_full = logs / 'chunks/transcript_full'
        chunks_compact = logs / 'chunks/transcript'
        stale_rebuild = logs / 'chunks/.transcript_full.rebuild-123-0'
        for directory in (chunks_full, chunks_compact, stale_rebuild):
            directory.mkdir(parents=True, exist_ok=True)
        compact.write_bytes(b'{"step_index":0,"type":"USER_INPUT"}\n')
        full.write_bytes(b'{"step_index":0,"type":"USER_INPUT"}\n{"step_index":1,"type":"PLANNER_RESPONSE"}\n')
        (chunks_full / '00000000.jsonl').write_bytes(full.read_bytes())
        (chunks_compact / '00000000.jsonl').write_bytes(compact.read_bytes())
        (stale_rebuild / '00000000.jsonl').write_bytes(b'stale\n')
        before_db = main.db.read_bytes()
        before_compact = compact.read_bytes()
        before_full = full.read_bytes()

        # 1. 影子轮向 DB、紧凑转录、完整转录及 1.6.1 分片目录追加步骤后，恢复须还原双转录并彻底移除 chunks/。
        shadow = dict(folder=main.folder, source_root=main.folder, source_db=main.db, session=main.resume, step=1)
        folder, reason = tui_supervisor._clone_shadow_checkpoint(shadow)
        self.assertEqual((folder, reason), (main.folder, None))
        main.db.write_bytes(b'shadow-mutated-db')
        compact.write_bytes(before_compact + b'{"step_index":2,"type":"USER_INPUT"}\n')
        full.write_bytes(before_full + b'{"step_index":2,"type":"USER_INPUT"}\n')
        (chunks_full / '00000000.jsonl').write_bytes(full.read_bytes())
        tui_supervisor._recover_shadow_backup(main.folder)
        self.assertEqual(main.db.read_bytes(), before_db)
        self.assertEqual(compact.read_bytes(), before_compact)
        self.assertEqual(full.read_bytes(), before_full)
        self.assertFalse((logs / 'chunks').exists())
        self.assertFalse(list((main.folder / 'shadow').iterdir()))

        # 2. 兼容升级过渡期旧版 restore.json（不含 compact_size）：仍须安全清理 1.6.1 遗留的 logs/chunks/。
        chunks_full.mkdir(parents=True, exist_ok=True)
        (chunks_full / '00000000.jsonl').write_bytes(before_full + b'{"step_index":2,"type":"USER_INPUT"}\n')
        folder, reason = tui_supervisor._clone_shadow_checkpoint(shadow)
        self.assertEqual((folder, reason), (main.folder, None))
        marker = main.folder / 'shadow/restore.json'
        legacy_saved = json.loads(marker.read_text(encoding='utf-8'))
        legacy_saved.pop('compact_size', None)
        marker.write_text(json.dumps(legacy_saved), encoding='utf-8')
        tui_supervisor._recover_shadow_backup(main.folder)
        self.assertFalse((logs / 'chunks').exists())

        # 3. logs/chunks 指向外部目录的符号链接时，克隆必须拒绝且恢复必须抛越界错误，绝不删外部文件。
        outside = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sentinel = outside / 'keep.txt'
        sentinel.write_text('do-not-delete', encoding='utf-8')
        (logs / 'chunks').symlink_to(outside, target_is_directory=True)
        self.assertEqual(tui_supervisor._clone_shadow_checkpoint(shadow), (None, 'clone_error'))
        (logs / 'chunks').unlink()
        folder, reason = tui_supervisor._clone_shadow_checkpoint(shadow)
        self.assertEqual((folder, reason), (main.folder, None))
        (logs / 'chunks').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, '影子恢复目录越界'):
            tui_supervisor._recover_shadow_backup(main.folder)
        self.assertTrue(sentinel.exists())
        (logs / 'chunks').unlink()
        tui_supervisor._recover_shadow_backup(main.folder)

    def test_main_preempts_shadow_before_using_workspace(self):
        """单工位主轮打断在途影子，等退出及回滚后从原位置继续。@return 无。"""
        self.owner.config['max_workers'] = 1
        prefix = [QUESTION, ANSWER, QUESTION]
        self._send(prefix, messages=True)
        main = self.actors[-1]
        before = main.db.read_bytes()
        started, stopped = Event(), Event()
        ask = FixtureActor.ask

        def overlap(actor, prompt, until, cancelled, **kwargs):
            if prompt == tui_supervisor.AWAY_SUMMARY_PROMPT:
                ask(actor, prompt, until, cancelled, **kwargs)
                # 首次关闭失败时，主轮须等回收线程真正关停写者。
                actor.close = Mock(wraps=actor.close, side_effect=[OSError('仍在退出'), DEFAULT])
                started.set()
                if cancelled.wait(3):
                    stopped.set()
                    raise InputError('request_cancelled')
                self.fail('主轮未取消在途影子')
            self.assertTrue(stopped.is_set())
            self.assertFalse(self.actors[-2].alive())
            self.assertEqual(self.actors[-2].close.call_count, 2)
            self.assertEqual(actor.db, main.db)
            self.assertEqual(actor.db.read_bytes(), before)
            return ask(actor, prompt, until, cancelled, **kwargs)

        with patch.object(FixtureActor, 'ask', overlap):
            away = {'role': 'user', 'parts': [{'text': tui_supervisor.AWAY_SUMMARY_PROMPT}]}
            self.owner.submit(self._submission([*prefix, ANSWER, away], messages=True))
            self.assertTrue(started.wait(3))
            self._send([*prefix, ANSWER, QUESTION], messages=True)
        self.assertFalse(self.owner.shadow_attached)
        self.assertEqual(self.actors[-1].prompts, ['继续'])

    def test_upgrade_retention_matches_four_generation_lookup_window(self):
        """upgrade.db 保留窗口与监督器前 4 代检索窗对齐：连续升级不无限累积，空升过窗自动清理且保留防重凭据。@return 无。"""
        runtime = SimpleNamespace(_root=lambda row: self.root)
        # 1. 空闲连续升级 4 次（gen 1 -> 5）：第 1 代 upgrade.db 仍在 4 代窗口内，保留且可命中恢复
        self._send([QUESTION])
        first_actor = self.actors[-1]
        first_scope = first_actor.folder
        (first_scope / 'cancelled').write_text('keep\n')
        self.owner.close()
        for gen in (1, 2, 3, 4):
            clear_work_copies(runtime, {'generation': gen}, upgrade=True)
            clear_work_copies(runtime, {'generation': gen}, keep_upgrade=True)
            self.assertEqual(len(list(self.root.rglob('upgrade.db'))), 1, f'gen={gen}')
        self._start(5)
        resumed = self._send([QUESTION, ANSWER, QUESTION])
        self.assertEqual(resumed.get('checkpoint_resume'), 'upgrade')
        self.assertEqual(first_actor.resume, self.actors[-1].resume)

        # 第 5 次升级（gen 5 -> 6）：第 1 代已超出前 4 代检索窗（5 - 1 >= 4），其 upgrade.db/WAL 须清理，但防重文件保留
        self.owner.close()
        (first_scope / 'upgrade.db-wal').write_bytes(b'wal')
        clear_work_copies(runtime, {'generation': 5}, upgrade=True)
        self.assertFalse((first_scope / 'upgrade.db').exists())
        self.assertFalse((first_scope / 'upgrade.db-wal').exists())
        self.assertTrue((first_scope / 'session.json').exists())
        self.assertTrue((first_scope / 'cancelled').exists())

        # 2. 活跃会话连续升级至第 10 代：盘上留存的 upgrade.db 始终不超过 4 份
        history = [QUESTION, ANSWER, QUESTION, ANSWER]
        for gen in range(6, 11):
            self._start(gen)
            history = [*history, QUESTION]
            self._send(history)
            history = [*history, ANSWER]
            self.owner.close()
            clear_work_copies(runtime, {'generation': gen}, upgrade=True)
            clear_work_copies(runtime, {'generation': gen}, keep_upgrade=True)
            self.assertLessEqual(len(list(self.root.rglob('upgrade.db'))), 4, f'gen={gen}')
        self.assertEqual(len(list(self.root.rglob('upgrade.db'))), 4)

    def test_parked_tool_upgrade_survives_four_idle_generations_and_evicts_on_fifth(self):
        """未过期停放工具在 4 代窗口内连续空升可走 upgrade_tool 恢复；第 5 次过窗清理旧库并保留防重凭据。@return 无。"""
        runtime = SimpleNamespace(_root=lambda row: self.root)
        pending = self._park()
        parked_scope = self.actors[-1].folder
        (parked_scope / 'unresolved').write_text('keep\n')
        self.owner.close()
        for gen in (1, 2, 3, 4):
            clear_work_copies(runtime, {'generation': gen}, upgrade=True)
            clear_work_copies(runtime, {'generation': gen}, keep_upgrade=True)
            self.assertTrue((parked_scope / 'upgrade.db').is_file(), f'gen={gen}')
        self._start(5)
        self._finish(pending, 'upgrade_tool')

        # 另起一轮停放并直接空升 5 次（gen 5 -> 10）：第 5 次（gen 9 -> 10）超出 4 代窗口，旧库与 WAL 清理，防重文件保留
        self.session = 'f' * 64
        pending2 = self._park()
        parked_scope2 = self.actors[-1].folder
        (parked_scope2 / 'cancelled').write_text('keep\n')
        self.owner.close()
        for gen in (5, 6, 7, 8):
            clear_work_copies(runtime, {'generation': gen}, upgrade=True)
        self.assertTrue((parked_scope2 / 'upgrade.db').is_file())
        (parked_scope2 / 'upgrade.db-wal').write_bytes(b'wal')
        clear_work_copies(runtime, {'generation': 9}, upgrade=True)
        self.assertFalse((parked_scope2 / 'upgrade.db').exists())
        self.assertFalse((parked_scope2 / 'upgrade.db-wal').exists())
        self.assertTrue((parked_scope2 / 'session.json').exists())
        self.assertTrue((parked_scope2 / 'cancelled').exists())
        self._start(10)
        # 过窗后退回冷历史分叉仍可正常完成（不卡死 409）
        fallback = self._send(pending2, tools=True, messages=True, fork=True)
        self.assertNotIn('checkpoint_resume', fallback)
        self.assertIsNotNone(self.actors[-1].seed)

    def test_parked_tool_resume_omitted_tools_and_shadow_cwd_isolation(self):
        """原库停放恢复省略 tools 时保留同目录去重、更换目录立即补注；影子轮不注入任何 CWD 提醒。@return 无。"""
        cwd_a, cwd_b = '/project/A', '/project/B'
        hint_a = interactive.client_cwd_hint(cwd_a)
        hint_b = interactive.client_cwd_hint(cwd_b)
        self.assertIn(cwd_a, hint_a)
        self.assertIn('<communication_style>', hint_a)
        self.assertIn('file://', hint_a)
        self.assertIn('workspace-relative paths', hint_a)

        # 1. 首轮携带工具与 cwd_a 停放，原库恢复省略 tools 且同目录不重复注入
        head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
        parked = self._send(head, messages=True, tools=True, client_cwd=cwd_a)
        self.assertEqual(parked['tool_park_reason'], 'hot_wait')
        self.assertIn(hint_a, self.actors[-1].prompts[-1])
        pending = [*head, {'role': 'model', 'parts': [{'functionCall': CALL}]}, REPLY]
        resumed_same = self._send(pending, messages=True, tools=False, client_cwd=cwd_a)
        self.assertEqual(resumed_same.get('checkpoint_resume'), 'parked_tool')
        self.assertIsNone(self.actors[-1].seed)
        self.assertNotIn(hint_a, self.actors[-1].prompts[-1])

        # 2. 再次停放后原库恢复省略 tools 且切换目录 cwd_b，必须补注新目录并更新检查点
        self.session = 'a' * 64
        parked2 = self._send(head, messages=True, tools=True, client_cwd=cwd_a)
        self.assertEqual(parked2['tool_park_reason'], 'hot_wait')
        resumed_changed = self._send(pending, messages=True, tools=False, client_cwd=cwd_b)
        self.assertEqual(resumed_changed.get('checkpoint_resume'), 'parked_tool')
        self.assertIsNone(self.actors[-1].seed)
        self.assertIn(hint_b, self.actors[-1].prompts[-1])
        saved = [json.loads(p.read_bytes()) for p in self.root.rglob('session.json')]
        self.assertTrue(any(item.get('cwd_hint_cwd') == cwd_b for item in saved))

        # 3. 影子轮即便同时带有工具声明与 client_cwd 也绝不注入 CWD 提醒，保持离席摘要提示词纯净
        shadow_raw = self._submission(
            [*pending, ANSWER, {'role': 'user', 'parts': [{'text': tui_supervisor.AWAY_SUMMARY_PROMPT}]}],
            messages=True, tools=True, client_cwd=cwd_a,
        )
        shadow_raw.pop('client_session')
        shadow_raw['shadow_session'] = self.session
        self.owner.submit(shadow_raw)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == shadow_raw['request_id'] and kind == 'job_finalized':
                self.assertEqual(data.get('status'), 'completed', data)
                self.assertEqual(data.get('tui_diagnostic', {}).get('shadow_fork'), 'exact', data)
                break
        self.assertEqual(self.actors[-1].prompts[-1], tui_supervisor.AWAY_SUMMARY_PROMPT)

    def test_161_upgrade_checkpoint_rejects_missing_source_and_external_media_falls_back(self) -> None:
        """1.6.1 必须拒绝缺失 source_sha256 的历史 1.5.20 检查点，且升级交接遇 .user_uploaded 外存媒体时干净回落历史重导入。@return 无。"""
        sha_161 = interactive.KNOWN_SOURCES['1.6.1'][1]
        head = [{'role': 'user', 'parts': [{'text': '带图问题'}]}]
        self._send(head, messages=True, tools=False)

        # 模拟旧版 1.5.20 检查点未写入 source_sha256 字段，并经 clear_work_copies(upgrade=True) 封存 upgrade.db。
        sessions = list(self.root.rglob('session.json'))
        self.assertTrue(sessions)
        for path in sessions:
            data = json.loads(path.read_bytes())
            if isinstance(data.get('restart'), dict):
                data['restart'].pop('source_sha256', None)
                path.write_text(json.dumps(data))
        self.owner.close()
        runtime = SimpleNamespace(_root=lambda row: self.root)
        clear_work_copies(runtime, {'generation': 1}, upgrade=True)
        self.assertTrue(list(self.root.rglob('upgrade.db')))

        # 1. 在 1.6.1 身份下，缺失 source_sha256 的旧 1.5.20 upgrade.db 不得跨二进制复用，必须走标准冷导入。
        with patch.object(interactive, 'SOURCE_VERSION', '1.6.1'), \
                patch.object(interactive, 'SOURCE_SHA', sha_161):
            self.revision = 'b' * 64
            self._start(2)
            follow = [*head, ANSWER, {'role': 'user', 'parts': [{'text': '跨二进制续问'}]}]
            diag_cross = self._send(follow, messages=True, tools=False)
            self.assertIsNone(diag_cross.get('checkpoint_resume'))
            self.assertIsNotNone(self.actors[-1].seed)

        # 2. 同 1.6.1 升级交接：使用真实 PNG inlineData 历史，当保留步骤含 /.user_uploaded/ 外存媒体时必须回落冷导入，
        #    断言重导入完整保留原 PNG 字节与数量，且不泄露任何旧容器 .user_uploaded 路径。
        with patch.object(interactive, 'SOURCE_VERSION', '1.6.1'), \
                patch.object(interactive, 'SOURCE_SHA', sha_161):
            import base64
            import struct
            import zlib
            def _png_chunk(tag, body):
                raw = tag + body
                return struct.pack('>I', len(body)) + raw + struct.pack('>I', zlib.crc32(raw) & 0xffffffff)
            png_bytes = (b'\x89PNG\r\n\x1a\n'
                         + _png_chunk(b'IHDR', struct.pack('>IIBBBBB', 2, 2, 8, 2, 0, 0, 0))
                         + _png_chunk(b'IDAT', zlib.compress(b'\x00' + b'\xff\x00\x00' * 2 + b'\x00' + b'\xff\x00\x00' * 2))
                         + _png_chunk(b'IEND', b''))
            png_b64 = base64.b64encode(png_bytes).decode('ascii')
            png_turn = {'role': 'user', 'parts': [{'text': '1.6.1 带图轮'}, {'inlineData': {'mimeType': 'image/png', 'data': png_b64}}]}
            self.owner.close()
            self.session = 'c' * 64
            self.revision = 'c' * 64
            self._start(3)
            self._send([png_turn], messages=True, tools=False)
            dbs = [p for p in self.root.rglob('*.db') if p.name != 'upgrade.db' and 'c' * 64 in str(p)]
            self.assertTrue(dbs)
            with sqlite3.connect(dbs[-1]) as con:
                row0 = con.execute('SELECT step_payload FROM steps WHERE idx=0').fetchone()
                con.execute('UPDATE steps SET step_payload=? WHERE idx=0',
                            (row0[0] + b'/native/agy-tui-sessions/old/home/.gemini/antigravity-cli/brain/s/.user_uploaded/uploaded_media_1.png',))
                con.commit()
            self.owner.close()
            clear_work_copies(runtime, {'generation': 3}, upgrade=True)
            self.revision = 'd' * 64
            self._start(4)
            diag_media = self._send(
                [png_turn, ANSWER, {'role': 'user', 'parts': [{'text': '升级后追问'}]}],
                messages=True, tools=False,
            )
            self.assertIsNone(diag_media.get('checkpoint_resume'))
            reimported = self.actors[-1]
            self.assertIsNotNone(reimported.seed)
            # 核对重导入保留了完整历史 PNG 字节且正文不含任何旧容器 .user_uploaded 路径。
            seed_steps, seed_images = reimported.seed
            self.assertEqual(len(seed_images), 1)
            self.assertEqual(seed_images[0]['mimeType'], 'image/png')
            self.assertEqual(base64.b64decode(seed_images[0]['data']), png_bytes)
            self.assertTrue(all('.user_uploaded' not in text for _, text in seed_steps))
            self.assertNotIn('.user_uploaded', reimported.prompts[-1])

            # 3. 同一 1.6.1 升级交接对不含外存媒体的纯文本会话依然命中 upgrade.db 保缓存。
            self.owner.close()
            self.session = 'e' * 64
            self.revision = 'e' * 64
            self._start(5)
            self._send([{'role': 'user', 'parts': [{'text': '1.6.1 纯文本轮'}]}], messages=True, tools=False)
            self.owner.close()
            clear_work_copies(runtime, {'generation': 5}, upgrade=True)
            self.revision = 'f' * 64
            self._start(6)
            diag_text = self._send(
                [{'role': 'user', 'parts': [{'text': '1.6.1 纯文本轮'}]}, ANSWER,
                 {'role': 'user', 'parts': [{'text': '升级后纯文本追问'}]}],
                messages=True, tools=False,
            )
            self.assertEqual(diag_text.get('checkpoint_resume'), 'upgrade')
            self.assertIsNone(self.actors[-1].seed)

    def test_remote_compaction_reinject_puts_cwd_and_lazy_hints_before_large_reminder(self) -> None:
        """远程压缩触发中途补注时，紧凑的 client_cwd_hint 与 LAZY_TOOL_HINT 必须排在长 tool_reminder 之前并落入 MCP 回包头部 4KB。@return 无。"""
        from agy_runtime import tui_caller_tools

        large_extension = '\n\n<system-reminder>\n' + ('LONG-PROJECT-RULES-' * 1500) + '\n</system-reminder>'
        self.assertGreater(len(large_extension.encode()), 25_000)
        active_cwd = '/workspace/flower-compaction'
        # 构造真实超预算的懒加载工具定义，自然触发 has_lazy_tools == True。
        big_desc = '说明' * 800
        tools = [TOOL] + [
            {'name': f'LazyTool{i}', 'description': big_desc,
             'parameters': {'type': 'object', 'properties': {'arg': {'type': 'string', 'description': big_desc}}}}
            for i in range(12)
        ]
        normalized_tools = interactive.tool_definitions({'tools': [{'functionDeclarations': tools}]})
        self.assertTrue(tui_caller_tools.has_lazy_tools(normalized_tools))

        captured_results = []
        original_ask = FixtureActor.ask

        def ask_with_checkpoint(actor, prompt, until, cancelled, *, before_write, **options):
            answer = original_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
            if answer.get('calls'):
                # 模拟工具轮中途原厂执行远程压缩，checkpoint_step 晚于首轮注入步骤。
                answer['checkpoint_step'] = answer['step'] + 5
            return answer

        def capture_resume(actor, results, until, cancelled, *, on_delivered, **options):
            captured_results.append(deepcopy(results))
            return actor.ask('继续', until, cancelled, before_write=on_delivered)

        head = [{'role': 'user', 'parts': [{'text': '读取'}, {'text': large_extension}]}]
        pending = [*head, {'role': 'model', 'parts': [{'functionCall': CALL}]}, REPLY]
        parent = self._submission(head, messages=True, tools=True, client_cwd=active_cwd, extension=1)
        parent['body']['tools'] = [{'functionDeclarations': tools}]
        parent['system_prompt_policy'] = {**system_prompt.default_policy(), 'use_native_defaults': True}
        child = self._submission(pending, messages=True, tools=True, client_cwd=active_cwd, extension=1)
        child['body']['tools'] = [{'functionDeclarations': tools}]
        child['system_prompt_policy'] = {**system_prompt.default_policy(), 'use_native_defaults': True}
        child.update(previous_tool_attempt=parent['request_id'], previous_tool_revision=self.revision,
                     credential_snapshot=deepcopy(parent['credential_snapshot']))

        control = dict(request_id=str(uuid4()), previous_request_id=parent['request_id'], api_token_id=3,
                       body=deepcopy(child['body']))

        emit = self.owner.emit
        submitted_child = False

        def on_event(kind, req=None, **data):
            nonlocal submitted_child
            emit(kind, req, **data)
            if not submitted_child and data.get('event', {}).get('native_tool_pending'):
                submitted_child = True
                self.owner.finish_tools(control, Event())
                self.owner.submit(child)

        with patch.object(system_prompt, '_rule', return_value=({}, 'a' * 64)), \
                patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 5), \
                patch.object(self.owner, 'emit', on_event), \
                patch.object(FixtureActor, 'ask', ask_with_checkpoint), \
                patch.object(FixtureActor, 'resume_tools', capture_resume):
            self.owner.submit(parent)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if kind == 'rejected':
                    self.fail(f'unexpected rejected: {req} {data}')
                if req == child['request_id'] and kind == 'job_finalized':
                    self.assertEqual(data.get('status'), 'completed', data)
                    break

        self.assertEqual(len(captured_results), 1)
        delivered_results = captured_results[0]
        self.assertEqual(len(delivered_results), 1)
        self.assertIn('system_reminder', delivered_results[0])
        self.assertIn('tool_reminder', delivered_results[0])

        # 验证 steer 拆分计划：短工具响应留在 MCP，紧凑提示与 28KB 长规则整体转入 steer 通道。
        plan = tui_caller_tools.plan_steer(delivered_results)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.replaced_texts, ())
        self.assertEqual(plan.steered_indices, frozenset({0}))
        self.assertEqual(plan.mcp_results[0]['response'], REPLY['parts'][0]['functionResponse']['response'])
        self.assertIn('LONG-PROJECT-RULES-', plan.steer_text)

        # 通过真实 CallerTools.deliver() 序列化降级回 MCP 时的 reply JSON，验证紧凑提示 + user_followup
        # 均严格排在 28KB 长规则之前，并落入原厂 10KB 截断的头部 4KB 保留窗内。
        with_followup = [{**delivered_results[0], 'user_followup': '请先只修登录接口'}]
        caller = tui_caller_tools.CallerTools(self.root, normalized_tools)
        self.addCleanup(caller.close)
        call_file = caller.folder / 'call-001.json'
        call_file.write_text('{}', encoding='utf-8')
        caller.batch = {'calls': [CALL], 'bound': {0: call_file}, 'results': None}
        caller.accept(with_followup)
        caller.deliver()
        reply_payload = json.loads((caller.folder / 'reply-001.json').read_bytes())
        self.assertNotIn('structuredContent', reply_payload)
        joined = '\n'.join(block['text'] for block in reply_payload['content'])
        cwd_text = interactive.client_cwd_hint(active_cwd)
        lazy_text = interactive.LAZY_TOOL_HINT.strip()
        followup_text = '请先只修登录接口'
        cwd_pos = joined.find(cwd_text)
        lazy_pos = joined.find(lazy_text)
        followup_pos = joined.find(followup_text)
        rem_pos = joined.find('LONG-PROJECT-RULES-')
        self.assertGreaterEqual(cwd_pos, 0)
        self.assertGreater(lazy_pos, cwd_pos)
        self.assertGreater(followup_pos, lazy_pos)
        self.assertGreater(rem_pos, followup_pos)
        # 两条紧凑纠偏指引与用户中途插话的结束偏移均必须落在原厂 10KB 截断保留的头部 4KB 窗口内。
        self.assertLess(len(joined[:followup_pos + len(followup_text)].encode('utf-8')), 4096)

    def test_fallback_truncated_reminder_preserves_step_and_steered_advances(self):
        """降级 MCP 截断长 tool_reminder 时不推进 reminder_step、同循环不刷屏、下轮自动补回；steer 成功则立即推进。@return 无。"""
        large_extension = '\n\n<system-reminder>\n' + ('LONG-RULE-BLOCK-' * 1600) + '\n</system-reminder>'
        self.assertGreater(len(large_extension.encode('utf-8')), 25_000)

        cases = (
            ('fallback_all', 'a', False, None, False),
            ('partial_without_reminder', 'c', True, False, False),
            ('steered_with_reminder', 'b', True, True, True),
        )
        for case_name, sess_char, steered_success, reminder_steered, expect_advanced in cases:
            with self.subTest(case=case_name):
                self.session = sess_char * 64
                call_2 = {'id': 'call-2', 'name': 'Read', 'args': {'path': 'b.py'}}
                reply_2 = {'role': 'user', 'parts': [{'functionResponse': {'id': 'call-2', 'name': 'Read',
                                                                          'response': {'content': 'done'}}}]}
                delivered_batches = []
                asked_prompts = []
                original_ask = FixtureActor.ask

                def script_ask(actor, prompt, until, cancelled, *, before_write, **options):
                    asked_prompts.append(prompt)
                    answer = original_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
                    if prompt.startswith('读取'):
                        # 工具调用 1 前模拟原厂远程压缩（checkpoint_step 晚于首轮 user_step）。
                        answer['checkpoint_step'] = answer['step'] + 5
                    return answer

                def script_resume(actor, results, until, cancelled, *, on_delivered, **options):
                    delivered_batches.append(deepcopy(results))
                    actor.last_delivery_steered = steered_success
                    if reminder_steered is not None:
                        actor.last_delivery_reminder_steered = reminder_steered
                    if len(delivered_batches) == 1:
                        on_delivered()
                        # 同一工具循环再发第 2 笔工具调用，验证轮内去重不会重复刷屏。
                        step = (actor.after_planner or 1) + 2
                        with closing(sqlite3.connect(actor.db)) as db, db:
                            db.execute('INSERT INTO steps VALUES(?,15,3,NULL,?,0)', (step, b'planner2'))
                            db.execute('INSERT INTO steps VALUES(?,132,1,NULL,?,0)', (step + 1, b'pending2'))
                        actor.after_planner = step
                        actor.caller = SimpleNamespace(batch={'step': step, 'session': actor.resume, 'calls': [call_2],
                                                              'planner_sha256': hashlib.sha256(b'p2').hexdigest(), 'results': None})
                        return {'session': actor.resume, 'step': step, 'user_step': 0, 'text': '',
                                'usage': {}, 'output_tokens': 1, 'calls': [call_2], 'worker_id': 'synthetic'}
                    return original_ask(actor, '继续', until, cancelled, before_write=on_delivered)

                head = [{'role': 'user', 'parts': [{'text': '读取'}, {'text': large_extension}]}]
                step1 = [*head, {'role': 'model', 'parts': [{'functionCall': CALL}]}, REPLY]
                step2 = [*step1, {'role': 'model', 'parts': [{'functionCall': call_2}]}, reply_2]
                next_turn = [*step2, ANSWER, {'role': 'user', 'parts': [{'text': '下一轮追问'}]}]

                parent = self._submission(head, messages=True, tools=True, extension=1)
                child1 = self._submission(step1, messages=True, tools=True, extension=1)
                child1.update(previous_tool_attempt=parent['request_id'], previous_tool_revision=self.revision,
                              credential_snapshot=deepcopy(parent['credential_snapshot']))
                child2 = self._submission(step2, messages=True, tools=True, extension=1)
                child2.update(previous_tool_attempt=child1['request_id'], previous_tool_revision=self.revision,
                              credential_snapshot=deepcopy(parent['credential_snapshot']))

                stage = [0]
                emit = self.owner.emit

                def on_event(kind, req=None, **data):
                    emit(kind, req, **data)
                    if data.get('event', {}).get('native_tool_pending'):
                        if stage[0] == 0:
                            stage[0] = 1
                            self.owner.finish_tools({'request_id': str(uuid4()), 'previous_request_id': parent['request_id'],
                                                     'api_token_id': 3, 'body': deepcopy(child1['body'])}, Event())
                            self.owner.submit(child1)
                        elif stage[0] == 1:
                            stage[0] = 2
                            self.owner.finish_tools({'request_id': str(uuid4()), 'previous_request_id': child1['request_id'],
                                                     'api_token_id': 3, 'body': deepcopy(child2['body'])}, Event())
                            self.owner.submit(child2)

                with patch.object(system_prompt, '_rule', return_value=({}, 'a' * 64)), \
                        patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 5), \
                        patch.object(self.owner, 'emit', on_event), \
                        patch.object(FixtureActor, 'ask', script_ask), \
                        patch.object(FixtureActor, 'resume_tools', script_resume):
                    self.owner.submit(parent)
                    while True:
                        kind, req, data = self.events.get(timeout=5)
                        if kind == 'rejected':
                            self.fail(f'unexpected rejected: {req} {data}')
                        if req == child2['request_id'] and kind == 'job_finalized':
                            self.assertEqual(data.get('status'), 'completed', data)
                            break

                    # 工具步 1 附带 28KB tool_reminder，工具步 2 无论是否降级都因去重不再重复刷屏。
                    self.assertEqual(len(delivered_batches), 2)
                    self.assertIn('tool_reminder', delivered_batches[0][-1])
                    self.assertNotIn('tool_reminder', delivered_batches[1][-1])

                    followup = self._submission(next_turn, messages=True, tools=True, extension=1)
                    followup['credential_snapshot'] = deepcopy(parent['credential_snapshot'])
                    self.owner.submit(followup)
                    while True:
                        kind, req, data = self.events.get(timeout=5)
                        if kind == 'rejected':
                            self.fail(f'unexpected rejected: {req} {data}')
                        if req == followup['request_id'] and kind == 'job_finalized':
                            self.assertEqual(data.get('status'), 'completed', data)
                            break

                self.assertGreaterEqual(len(asked_prompts), 2)
                if expect_advanced:
                    # steer 已完整送达长规则，下一轮不再重复补注。
                    self.assertNotIn('LONG-RULE-BLOCK-', asked_prompts[-1])
                else:
                    # 全部降级或部分 steer 下长规则仍留 MCP 被截断，下一轮 192KB <USER_REQUEST> 自动无损补回一次。
                    self.assertIn('LONG-RULE-BLOCK-', asked_prompts[-1])

    def test_legacy_pinned_module_keeps_user_followup_before_large_reminder(self):
        """旧钉选内核（无 TOOL_OUTPUT_STEER）触发压缩补注且带 user_followup 时，插话须合并到长规则前且不重复交付。@return 无。"""
        large_extension = '\n\n<system-reminder>\n' + ('LEGACY-LONG-RULE-' * 1600) + '\n</system-reminder>'
        active_cwd = '/workspace/legacy-kernel'
        captured_results = []
        original_ask = FixtureActor.ask

        def ask_with_checkpoint(actor, prompt, until, cancelled, *, before_write, **options):
            answer = original_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
            if answer.get('calls'):
                answer['checkpoint_step'] = answer['step'] + 5
            return answer

        def capture_resume(actor, results, until, cancelled, *, on_delivered, **options):
            captured_results.append(deepcopy(results))
            return original_ask(actor, '继续', until, cancelled, before_write=on_delivered)

        head = [{'role': 'user', 'parts': [{'text': '读取'}, {'text': large_extension}]}]
        followup_reply = {
            'role': 'user',
            'parts': [REPLY['parts'][0], {'text': '请先只改测试文件'}],
        }
        pending = [*head, {'role': 'model', 'parts': [{'functionCall': CALL}]}, followup_reply]
        parent = self._submission(head, messages=True, tools=True, client_cwd=active_cwd, extension=1)
        child = self._submission(pending, messages=True, tools=True, client_cwd=active_cwd, extension=1)
        child.update(previous_tool_attempt=parent['request_id'], previous_tool_revision=self.revision,
                     credential_snapshot=deepcopy(parent['credential_snapshot']))
        control = dict(request_id=str(uuid4()), previous_request_id=parent['request_id'], api_token_id=3,
                       body=deepcopy(child['body']))

        emit = self.owner.emit
        submitted_child = False

        def on_event(kind, req=None, **data):
            nonlocal submitted_child
            emit(kind, req, **data)
            if not submitted_child and data.get('event', {}).get('native_tool_pending'):
                submitted_child = True
                self.owner.finish_tools(control, Event())
                self.owner.submit(child)

        with patch.object(interactive, 'TOOL_OUTPUT_STEER', False), \
                patch.object(system_prompt, '_rule', return_value=({}, 'a' * 64)), \
                patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 5), \
                patch.object(self.owner, 'emit', on_event), \
                patch.object(FixtureActor, 'ask', ask_with_checkpoint), \
                patch.object(FixtureActor, 'resume_tools', capture_resume):
            self.owner.submit(parent)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if kind == 'rejected':
                    self.fail(f'unexpected rejected: {req} {data}')
                if req == child['request_id'] and kind == 'job_finalized':
                    self.assertEqual(data.get('status'), 'completed', data)
                    break

        self.assertEqual(len(captured_results), 1)
        item = captured_results[0][0]
        self.assertIn('system_reminder', item)
        self.assertNotIn('tool_reminder', item)
        # user_followup 已并入 system_reminder 排在长规则前，原键已移除杜绝重复交付。
        self.assertNotIn('user_followup', item)
        rem = item['system_reminder']
        cwd_pos = rem.find(interactive.client_cwd_hint(active_cwd))
        followup_pos = rem.find('[工具结果之后的用户消息]\n请先只改测试文件')
        rule_pos = rem.find('LEGACY-LONG-RULE-')
        self.assertGreaterEqual(cwd_pos, 0)
        self.assertGreater(followup_pos, cwd_pos)
        self.assertGreater(rule_pos, followup_pos)
        self.assertLess(len(rem[:followup_pos + len('[工具结果之后的用户消息]\n请先只改测试文件')].encode('utf-8')), 4096)

    def test_pdf_user_mixed_numbering_cold_budget_and_parked_rollback_preservation(self):
        """核对多页 PDF 与图片混排编号、冷历史从新到旧配额分配，以及停放恢复遇坏 PDF 时保护原检查点不损毁。@return 无。"""
        import base64
        from agy_runtime import pdf_render, tui_history

        png_b64 = (
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )
        png_bytes = base64.b64decode(png_b64)

        def fake_pdf_b64(pages, tag):
            return base64.b64encode(f'%PDF-1.4\n%PAGES={pages}\n%TAG={tag}\n'.encode('ascii')).decode('ascii')

        def fake_render(raw_bytes, *, max_pages=100, dpi=0, max_edge=0, max_output_bytes=32 * 1024 * 1024,
                        until=None, render_deadline=None, cancelled=None, field='/body/contents'):
            if b'CORRUPT' in raw_bytes:
                raise InputError('invalid_gemini_media', field=field)
            marker = raw_bytes.split(b'%PAGES=', 1)[1].split(b'\n', 1)[0]
            total = int(marker)
            count = min(total, max_pages)
            return total, [png_bytes for _ in range(count)]

        with patch.object(pdf_render, 'render_pdf_bytes', side_effect=fake_render):
            # 1. 当前轮混合 3 页 PDF + 1 张 PNG，验证展开为 4 张图且按真实序号范围生成名称标签。
            self.session = '1' * 64
            user_turn = {'role': 'user', 'parts': [
                {'text': '请对照两个附件'},
                {'inlineData': {'mimeType': 'application/pdf', 'data': fake_pdf_b64(3, 'cur'), 'displayName': 'spec.pdf'}},
                {'inlineData': {'mimeType': 'image/png', 'data': png_b64, 'displayName': 'ui.png'}},
            ]}
            self._send([user_turn], messages=True, tools=False)
            self.assertEqual(len(self.actors[-1].images_received[-1]), 4)
            prompt = self.actors[-1].prompts[-1]
            self.assertIn('本轮附件名称（按序号）', prompt)
            self.assertIn('"1-3": "spec.pdf"', prompt)
            self.assertIn('"4": "ui.png"', prompt)

            # 2. 冷历史合并偏移 + 从新到旧配额 + 单次解码校验：
            #    历史含 2 张旧图，当前轮含 3 页 spec.pdf + 1 张 ui.png，合并后历史占 1-2，当前轮名称标签必须为 3-5 与 6。
            self.session = '4' * 64
            cold_history = [
                {'role': 'user', 'parts': [
                    {'text': '历史轮'},
                    {'inlineData': {'mimeType': 'image/png', 'data': png_b64}},
                    {'inlineData': {'mimeType': 'image/png', 'data': png_b64}},
                ]},
                ANSWER,
                user_turn,
            ]
            self._send(cold_history, messages=True, tools=False)
            cold_actor = self.actors[-1]
            self.assertIsNotNone(cold_actor.seed)
            self.assertEqual(len(cold_actor.seed[1]), 2)
            self.assertEqual(len(cold_actor.images_received[-1]), 4)
            self.assertIn('"3-5": "spec.pdf"', cold_actor.prompts[-1])
            self.assertIn('"6": "ui.png"', cold_actor.prompts[-1])

            # 2a. 反向混排回归（P1-2）：历史含 3 页 PDF、当前轮仅带单张具名 PNG，截图最终名称编号须偏移为 4。
            self.session = '6' * 64
            reverse_cold = [
                {'role': 'user', 'parts': [
                    {'text': '历史含三页文档'},
                    {'inlineData': {'mimeType': 'application/pdf', 'data': fake_pdf_b64(3, 'histpdf'), 'displayName': 'hist.pdf'}},
                ]},
                ANSWER,
                {'role': 'user', 'parts': [
                    {'text': '请对照新截图'},
                    {'inlineData': {'mimeType': 'image/png', 'data': png_b64, 'displayName': 'ui.png'}},
                ]},
            ]
            self._send(reverse_cold, messages=False, tools=False)
            rev_actor = self.actors[-1]
            self.assertIsNotNone(rev_actor.seed)
            self.assertEqual(len(rev_actor.seed[1]), 3)
            self.assertEqual(len(rev_actor.images_received[-1]), 1)
            self.assertIn('"4": "ui.png"', rev_actor.prompts[-1])
            self.assertNotIn('"1": "ui.png"', rev_actor.prompts[-1])

            # 2b. 冷历史含旧 PDF(5页) + 较新 PDF(5页) + 当前轮 PDF(3页)，上限设为 8 页；同时核验历史 PDF 仅校验解码一次。
            budget = pdf_render.PdfBudget(max_pages=8)
            cur_expanded, cur_spans, cur_notes = pdf_render.expand_current_media(
                [{'type': 'pdf', 'mimeType': 'application/pdf', 'data': fake_pdf_b64(3, 'c'),
                  'displayName': 'c.pdf', 'field': '/body/contents/4/parts/0/inlineData/data'}],
                budget,
            )
            self.assertEqual(len(cur_expanded), 3)
            self.assertEqual(pdf_render.format_media_labels(cur_spans), {'1-3': 'c.pdf'})
            self.assertEqual(cur_notes, [])
            history_turns = [
                {'role': 'user', 'parts': [
                    {'inlineData': {'mimeType': 'image/png', 'data': png_b64}},
                    {'inlineData': {'mimeType': 'application/pdf', 'data': fake_pdf_b64(5, 'oldest'), 'displayName': 'old.pdf'}},
                ]},
                ANSWER,
                {'role': 'user', 'parts': [
                    {'inlineData': {'mimeType': 'application/pdf', 'data': fake_pdf_b64(5, 'newer'), 'displayName': 'new.pdf'}},
                ]},
                ANSWER,
            ]
            with patch.object(tui_history, 'inline_media', wraps=tui_history.inline_media) as wrapped_media:
                steps, hist_images = tui_history.native_history(history_turns, messages=True, pdf_budget=budget)
            # 1 张历史 PNG + 2 份历史 PDF，每份历史 PDF 仅经 _prerender_history_pdfs 校验一次（共 3 次），无重复解码。
            self.assertEqual(wrapped_media.call_count, 3)
            self.assertEqual(len(hist_images), 6)
            joined_steps = '\n'.join(text for _, text in steps)
            self.assertIn('"image":1', joined_steps)
            self.assertIn('"omitted":true', joined_steps)
            self.assertIn(pdf_render.OMITTED_HISTORY_NOTE, joined_steps)
            self.assertIn('"images":[2,3,4,5,6]', joined_steps)

            # 3. 停放恢复遇到坏 PDF 尾批：在替换原库前走 BeforeSendRejected，原 .db 与 session.json 完好无损；
            #    订正为合法 2 页 PDF 尾批并附带本轮 1 页 PDF + 截图，验证停放恢复复用检查点且当前名称偏移为 3 与 4。
            self.session = '2' * 64
            pending = deepcopy(self._park([QUESTION, ANSWER]))
            original = self.actors[-1]
            scope_dir = original.folder.parent.parent if original.folder.parent.name == 'workspaces' else original.folder
            state_file = scope_dir / 'session.json'
            before_db = original.db.read_bytes()
            before_state = state_file.read_bytes()

            bad_pending = deepcopy(pending)
            bad_pending[-1]['parts'][0]['functionResponse']['response'] = {
                'result': [
                    {'type': 'text', 'text': '坏 PDF'},
                    {'type': 'document', 'title': 'bad.pdf', 'source': {
                        'type': 'base64', 'media_type': 'application/pdf',
                        'data': fake_pdf_b64(2, 'CORRUPT'),
                    }},
                ]
            }
            bad_sub = self._submission(bad_pending, messages=True, tools=True)
            self.owner.submit(bad_sub)
            rejected_event = None
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == bad_sub['request_id'] and kind in ('rejected', 'job_finalized'):
                    rejected_event = (kind, data)
                    break
            self.assertEqual(rejected_event[0], 'rejected', rejected_event)
            self.assertEqual(rejected_event[1].get('code'), 'invalid_gemini_media')
            self.assertTrue(rejected_event[1].get('before_send'))
            self.assertEqual(original.db.read_bytes(), before_db)
            self.assertEqual(state_file.read_bytes(), before_state)
            self.assertFalse(list(original.db.parent.glob('*.tmp')))

            good_pending = deepcopy(pending)
            good_pending[-1]['parts'][0]['functionResponse']['response'] = {
                'result': [
                    {'type': 'text', 'text': '好 PDF'},
                    {'type': 'document', 'title': 'ok.pdf', 'source': {
                        'type': 'base64', 'media_type': 'application/pdf',
                        'data': fake_pdf_b64(2, 'GOOD'),
                    }},
                ]
            }
            good_pending[-1]['parts'].extend([
                {'text': '再看当前轮附件'},
                {'inlineData': {'mimeType': 'application/pdf', 'data': fake_pdf_b64(1, 'tailcur'), 'displayName': 'cur.pdf'}},
                {'inlineData': {'mimeType': 'image/png', 'data': png_b64, 'displayName': 'tail.png'}},
            ])
            resumed = self._send(good_pending, messages=True, tools=True)
            self.assertEqual(resumed.get('checkpoint_resume'), 'parked_tool')
            self.assertIsNone(self.actors[-1].seed)
            self.assertEqual(len(self.actors[-1].images_received[-1]), 4)
            self.assertIn('"3": "cur.pdf"', self.actors[-1].prompts[-1])
            self.assertIn('"4": "tail.png"', self.actors[-1].prompts[-1])

            # 4. P0-1 防重回归：完整历史带 PDF 在写入后异常落盘 unresolved，同一会话增量重发及相邻文本重新分片
            #    必须算出完全一致的 prompt_sha256 并被 unresolved 拦截，绝不重复提交。
            self.session = '5' * 64
            seed_turn = {'role': 'user', 'parts': [
                {'text': '首轮带图'},
                {'inlineData': {'mimeType': 'image/png', 'data': png_b64}},
            ]}
            self._send([seed_turn], messages=False, tools=False)
            pdf_part = {'inlineData': {'mimeType': 'application/pdf', 'data': fake_pdf_b64(1, 'dedup'), 'displayName': 'dedup.pdf'}}
            full_turn = [seed_turn, ANSWER, {'role': 'user', 'parts': [{'text': '请看附件'}, pdf_part]}]
            full_sub = self._submission(full_turn, messages=False, tools=False)
            ask_calls = [0]

            def fail_after_write(actor, prompt, until, cancelled, *, before_write, **options):
                ask_calls[0] += 1
                before_write()
                raise InputError('agy_tui_process_ended')

            with patch.object(FixtureActor, 'ask', fail_after_write):
                self.owner.submit(full_sub)
                while True:
                    kind, req, data = self.events.get(timeout=5)
                    if req == full_sub['request_id'] and kind in ('rejected', 'job_finalized'):
                        break
            self.assertEqual(ask_calls[0], 1)

            # 增量重发（contents 下标 2 -> 0）与相邻文本重分片（parts 下标 1 -> 2）均必须命中同一 unresolved 回执。
            for label, retry_contents in [
                ('incremental', [{'role': 'user', 'parts': [{'text': '请看附件'}, pdf_part]}]),
                ('resplit', [seed_turn, ANSWER, {'role': 'user', 'parts': [{'text': '请看'}, {'text': '附件'}, pdf_part]}]),
            ]:
                retry_sub = self._submission(retry_contents, messages=False, tools=False)
                with self.assertRaises(InputError, msg=label) as dup_ctx:
                    self.owner.submit(retry_sub)
                self.assertEqual(str(dup_ctx.exception), 'agy_tui_session_uncertain', label)
            self.assertEqual(ask_calls[0], 1)

    def test_finish_tools_extracts_messages_pdf_out_of_lock_and_keeps_waiting_job_on_error(self):
        """热工具回填在锁外抽取并渲染 Messages PDF/图片；坏 PDF、坏图片与缺依赖返回对应 control_error 且不伤原等待工具轮。@return 无。"""
        import base64
        from agy_runtime import pdf_render

        png_b64 = (
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )
        png_bytes = base64.b64decode(png_b64)
        good_pdf_b64 = base64.b64encode(b'%PDF-1.4\n%GOOD\n').decode('ascii')
        corrupt_pdf_b64 = base64.b64encode(b'%PDF-1.4\n%CORRUPT\n').decode('ascii')
        missing_pdf_b64 = base64.b64encode(b'%PDF-1.4\n%MISSING\n').decode('ascii')

        def fake_render(raw_bytes, *, max_pages=100, dpi=0, max_edge=0, max_output_bytes=32 * 1024 * 1024,
                        until=None, render_deadline=None, cancelled=None, field='/body/contents'):
            if b'%CORRUPT' in raw_bytes:
                raise InputError('invalid_gemini_media', field=field)
            if b'%MISSING' in raw_bytes:
                raise InputError('agy_pdf_renderer_unavailable')
            return 2, [png_bytes, png_bytes]

        self.session = '3' * 64
        head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
        parent = self._submission(head, messages=True, tools=True)

        control_events = []
        emit = self.owner.emit
        tool_ready = Event()
        delivered_results = []

        def on_event(kind, req=None, **data):
            emit(kind, req, **data)
            if kind in ('control_error', 'tools_finished'):
                control_events.append((req, kind, data))
            if data.get('event', {}).get('native_tool_pending'):
                tool_ready.set()

        def capture_resume(actor, results, until, cancelled, *, on_delivered, **options):
            delivered_results.append(deepcopy(results))
            return FixtureActor.ask(actor, '继续', until, cancelled, before_write=on_delivered)

        def call_finish(result_blocks):
            body = deepcopy(parent['body'])
            body['contents'].extend([
                {'role': 'model', 'parts': [{'functionCall': CALL}]},
                {'role': 'user', 'parts': [{'functionResponse': {
                    'id': CALL['id'], 'name': CALL['name'], 'response': {'result': result_blocks},
                }}]},
            ])
            req_id = str(uuid4())
            done = Event()
            self.owner.finish_tools({
                'request_id': req_id, 'previous_request_id': parent['request_id'],
                'api_token_id': 3, 'body': body,
            }, done)
            self.assertTrue(done.wait(5))
            matched = [e for e in control_events if e[0] == req_id]
            self.assertEqual(len(matched), 1)
            return matched[0][1], matched[0][2], body

        with patch.object(pdf_render, 'render_pdf_bytes', side_effect=fake_render), \
                patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 5), \
                patch.object(self.owner, 'emit', on_event), \
                patch.object(FixtureActor, 'resume_tools', capture_resume):
            self.owner.submit(parent)
            self.assertTrue(tool_ready.wait(5))

            # 1. 坏 PDF -> control_error 携带精确字段路径，原等待工具轮存活且未写 receipt
            kind, data, _ = call_finish([{'type': 'document', 'source': {
                'type': 'base64', 'media_type': 'application/pdf', 'data': corrupt_pdf_b64,
            }}])
            self.assertEqual(
                (kind, data.get('code')),
                ('control_error', 'invalid_gemini_media:/body/contents/2/parts/0/functionResponse/response/result/0/source/data'),
            )
            self.assertIsNone(self.owner.jobs[parent['request_id']].receipt)

            # 2. 坏 PNG 图片 -> control_error 携带精确字段路径，不误退化 503
            kind, data, _ = call_finish([{'type': 'image', 'source': {
                'type': 'base64', 'media_type': 'image/png', 'data': base64.b64encode(b'not-a-png').decode('ascii'),
            }}])
            self.assertEqual(
                (kind, data.get('code')),
                ('control_error', 'invalid_gemini_png:/body/contents/2/parts/0/functionResponse/response/result/0/source/data'),
            )
            self.assertIsNone(self.owner.jobs[parent['request_id']].receipt)

            # 3. 缺渲染依赖 -> control_error('agy_pdf_renderer_unavailable')
            kind, data, _ = call_finish([{'type': 'document', 'source': {
                'type': 'base64', 'media_type': 'application/pdf', 'data': missing_pdf_b64,
            }}])
            self.assertEqual((kind, data.get('code')), ('control_error', 'agy_pdf_renderer_unavailable'))
            self.assertIsNone(self.owner.jobs[parent['request_id']].receipt)

            # 4. 订正为合法 PDF + 截图 -> tools_finished，随后提交跟随轮成功交付 3 张 steer 图且不含裸 PDF base64
            kind, _, good_body = call_finish([
                {'type': 'text', 'text': '工具文本'},
                {'type': 'document', 'title': 'manual.pdf', 'source': {
                    'type': 'base64', 'media_type': 'application/pdf', 'data': good_pdf_b64,
                }},
                {'type': 'image', 'source': {
                    'type': 'base64', 'media_type': 'image/png', 'data': png_b64,
                }},
            ])
            self.assertEqual(kind, 'tools_finished')
            child = self._submission(good_body['contents'], messages=True, tools=True)
            child.update(previous_tool_attempt=parent['request_id'], previous_tool_revision=self.revision,
                         credential_snapshot=deepcopy(parent['credential_snapshot']))
            self.owner.submit(child)
            while True:
                ev_kind, req, ev_data = self.events.get(timeout=5)
                if ev_kind == 'rejected':
                    self.fail(f'unexpected rejected: {req} {ev_data}')
                if req == child['request_id'] and ev_kind == 'job_finalized':
                    self.assertEqual(ev_data.get('status'), 'completed', ev_data)
                    break

        self.assertEqual(len(delivered_results), 1)
        item = delivered_results[0][0]
        self.assertEqual(len(item['_steer_images']), 3)
        serialized = json.dumps(item['response'], ensure_ascii=False)
        self.assertNotIn(good_pdf_b64, serialized)
        self.assertNotIn(png_b64, serialized)
        self.assertIn('"images": [1, 2]', serialized)
        self.assertIn('"image": 3', serialized)

    def test_hot_tool_attachment_too_large_emits_before_send_rejected_and_allows_shrunk_retry(self):
        """热工具轮交付前遇 AttachmentTooLarge 关闭脏进程、发 before_send rejected 保留字段且不留 unresolved，缩小视频重提可成功。@return 无。"""
        from agy_runtime import tui_history

        self.session = '4' * 64
        vid_huge = base64.b64encode(b'H' * 64).decode('ascii')
        vid_small = base64.b64encode(b'S' * 16).decode('ascii')
        err_field = '/body/contents/2/parts/0/functionResponse/response/result/1/source/data'
        head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
        parent = self._submission(head, messages=True, tools=True)
        emit = self.owner.emit
        tool_ready = Event()
        control_events = []

        def on_event(kind, req=None, **kw):
            emit(kind, req, **kw)
            if kw.get('event', {}).get('native_tool_pending'):
                tool_ready.set()
            if kind in ('control_error', 'tools_finished'):
                control_events.append((req, kind, kw))

        def fail_on_resume(actor_self, results, until, cancelled, *args, **kwargs):
            raise tui_history.AttachmentTooLarge(field=err_field)

        with patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 5), \
                patch.object(self.owner, 'emit', on_event), \
                patch.object(FixtureActor, 'resume_tools', fail_on_resume):
            self.owner.submit(parent)
            self.assertTrue(tool_ready.wait(5))
            huge_body = deepcopy(parent['body'])
            huge_body['contents'].extend([
                {'role': 'model', 'parts': [{'functionCall': CALL}]},
                {'role': 'user', 'parts': [{'functionResponse': {
                    'id': CALL['id'], 'name': CALL['name'], 'response': {
                        'result': [
                            {'type': 'text', 'text': '录屏完成'},
                            {'type': 'video', 'source': {'type': 'base64', 'media_type': 'video/mp4', 'data': vid_huge}},
                        ],
                    },
                }}]},
            ])
            fin_id = str(uuid4())
            fin_done = Event()
            self.owner.finish_tools({
                'request_id': fin_id, 'previous_request_id': parent['request_id'],
                'api_token_id': 3, 'body': huge_body,
            }, fin_done)
            self.assertTrue(fin_done.wait(5))
            self.assertEqual([e[1] for e in control_events if e[0] == fin_id], ['tools_finished'])

            child = self._submission(huge_body['contents'], messages=True, tools=True)
            child.update(
                previous_tool_attempt=parent['request_id'],
                previous_tool_revision=self.revision,
                credential_snapshot=deepcopy(parent['credential_snapshot']),
            )
            self.owner.submit(child)
            while True:
                ev_kind, req, ev_data = self.events.get(timeout=5)
                if req == child['request_id'] and ev_kind in ('rejected', 'job_finalized'):
                    self.assertEqual(ev_kind, 'rejected', ev_data)
                    self.assertEqual(ev_data.get('code'), 'media_too_large')
                    self.assertTrue(ev_data.get('before_send'))
                    self.assertEqual(ev_data.get('input_code'), 'media_too_large')
                    self.assertEqual(ev_data.get('input_field'), err_field)
                    break
            # 脏进程已关闭且不留 unresolved 墓碑，检查点干净回落 empty
            self.assertFalse(self.actors[0].alive())
            self.assertEqual(list(self.root.rglob('unresolved/*.json')), [])

        # 客户端缩小视频后重提同批次：首试报可分叉的 gemini_pending_results_mismatch（非 session_uncertain），
        # 网关随即以 tui_history_fork=True 重发并经冷导入把缩小后的视频送达新进程完成续答。
        shrunk_contents = [
            *head,
            {'role': 'model', 'parts': [{'functionCall': CALL}]},
            {'role': 'user', 'parts': [{'functionResponse': {
                'id': CALL['id'], 'name': CALL['name'], 'response': {
                    'result': [
                        {'type': 'text', 'text': '录屏完成'},
                        {'type': 'video', 'source': {'type': 'base64', 'media_type': 'video/mp4', 'data': vid_small}},
                    ],
                },
            }}]},
        ]
        with self.assertRaisesRegex(InputError, 'gemini_pending_results_mismatch'):
            self._send(shrunk_contents, messages=True, tools=True)
        retry_diag = self._send(shrunk_contents, messages=True, tools=True, fork=True)
        self.assertIsInstance(retry_diag, dict)
        self.assertIsInstance(self.actors[-1].seed, tuple)
        seed_media = self.actors[-1].seed[1]
        self.assertEqual(len(seed_media), 1)
        self.assertEqual(seed_media[0]['mimeType'], 'video/mp4')
        self.assertEqual(seed_media[0]['type'], 'video')
        self.assertEqual(seed_media[0]['data'], vid_small)

        # 匿名（无 client_session）热工具轮同样在超限后关闭脏进程并发 before_send rejected，
        # 随后由网关下发 tui_history_fork=True（仍无 client_session）直接经冷导入成功透传缩小视频。
        anon_parent = self._submission(head, messages=True, tools=True)
        anon_parent.pop('client_session', None)
        anon_tool_ready = Event()

        def on_anon_event(kind, req=None, **kw):
            emit(kind, req, **kw)
            if req == anon_parent['request_id'] and kw.get('event', {}).get('native_tool_pending'):
                anon_tool_ready.set()
            if kind in ('control_error', 'tools_finished'):
                control_events.append((req, kind, kw))

        with patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 5), \
                patch.object(self.owner, 'emit', on_anon_event), \
                patch.object(FixtureActor, 'resume_tools', fail_on_resume):
            self.owner.submit(anon_parent)
            self.assertTrue(anon_tool_ready.wait(5))
            anon_actor = self.actors[-1]
            anon_fin_id = str(uuid4())
            anon_fin_done = Event()
            self.owner.finish_tools({
                'request_id': anon_fin_id, 'previous_request_id': anon_parent['request_id'],
                'api_token_id': 3, 'body': huge_body,
            }, anon_fin_done)
            self.assertTrue(anon_fin_done.wait(5))
            self.assertEqual([e[1] for e in control_events if e[0] == anon_fin_id], ['tools_finished'])

            anon_child = self._submission(huge_body['contents'], messages=True, tools=True)
            anon_child.pop('client_session', None)
            anon_child.update(
                previous_tool_attempt=anon_parent['request_id'],
                previous_tool_revision=self.revision,
                credential_snapshot=deepcopy(anon_parent['credential_snapshot']),
            )
            self.owner.submit(anon_child)
            while True:
                ev_kind, req, ev_data = self.events.get(timeout=5)
                if req == anon_child['request_id'] and ev_kind in ('rejected', 'job_finalized'):
                    self.assertEqual(ev_kind, 'rejected', ev_data)
                    self.assertTrue(ev_data.get('before_send'))
                    self.assertEqual(ev_data.get('input_code'), 'media_too_large')
                    self.assertEqual(ev_data.get('input_field'), err_field)
                    break
            self.assertFalse(anon_actor.alive())

        anon_retry = self._submission(shrunk_contents, messages=True, tools=True, fork=True)
        anon_retry.pop('client_session', None)
        self.owner.submit(anon_retry)
        while True:
            ev_kind, req, ev_data = self.events.get(timeout=5)
            if req == anon_retry['request_id'] and ev_kind in ('rejected', 'job_finalized'):
                self.assertEqual(ev_kind, 'job_finalized', ev_data)
                self.assertEqual(ev_data.get('status'), 'completed', ev_data)
                break
        self.assertIsInstance(self.actors[-1].seed, tuple)
        anon_seed_media = self.actors[-1].seed[1]
        self.assertEqual(len(anon_seed_media), 1)
        self.assertEqual(anon_seed_media[0]['mimeType'], 'video/mp4')
        self.assertEqual(anon_seed_media[0]['data'], vid_small)

    def _scope_hash(self, token=3):
        """计算当前测试会话对应的监督器公开作用域散列。@param token 令牌编号。@return 64 位小写十六进制散列。"""
        identity = [self.owner.config[k] for k in ('account_id', 'environment_id', 'environment_generation')]
        return hashlib.sha256(json.dumps([*identity, token, self.session]).encode()).hexdigest()

    def test_parked_tool_allows_isolated_single_turn_new_dialogue_and_preserves_backfill(self):
        """停放检查点存在（含有效、已过期、换模型、Gemini/Messages 与多种工具）时，单轮无历史新对话须隔离执行成功，第 2 轮与热工具续轮复用隔离工作区，且原停放回填仍可热恢复。@return 无。"""
        multi_tools = [
            {'functionDeclarations': [
                TOOL,
                {'name': 'Bash', 'description': '执行命令', 'parameters': {'type': 'object'}},
                {'name': 'Edit', 'description': '编辑文件', 'parameters': {'type': 'object'}},
            ]},
        ]
        # 1. Messages + 同模型/换模型 + 多工具声明：隔离执行且原 parked_tool 零破坏，第 2 轮命中热缓存。
        self.session = uuid4().hex * 2
        pending = self._park([])
        parked_actor = self.actors[-1]
        scope = self._scope_hash()
        main_state = self.owner.sessions / scope / 'session.json'
        original_parked_bytes = main_state.read_bytes()

        fresh_q = {'role': 'user', 'parts': [{'text': '重开的新问题'}]}
        raw_same = self._submission([fresh_q], messages=True, tools=True, client_cwd='/workspace')
        raw_same['body']['tools'] = deepcopy(multi_tools)
        req_same = raw_same['request_id']
        self.owner.submit(raw_same)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == req_same and kind in ('job_finalized', 'rejected'):
                self.assertEqual(kind, 'job_finalized', data)
                self.assertEqual(data.get('status'), 'completed', data)
                break
        isolated_actor = self.actors[-1]
        self.assertIsNone(isolated_actor.previous)
        self.assertNotEqual(isolated_actor.folder, parked_actor.folder)
        self.assertEqual(main_state.read_bytes(), original_parked_bytes)
        guard_dir = self.owner.sessions / scope / 'parked-new-dialogue'
        self.assertFalse(list(guard_dir.glob('*.json')) if guard_dir.exists() else [])

        # 新对话第 2 轮经 history-workspaces 直接复用 isolated_actor 热进程。
        raw_t2 = self._submission([fresh_q, ANSWER, {'role': 'user', 'parts': [{'text': '第 2 轮追问'}]}],
                                  messages=True, tools=True, client_cwd='/workspace')
        raw_t2['body']['tools'] = deepcopy(multi_tools)
        req_t2 = raw_t2['request_id']
        self.owner.submit(raw_t2)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == req_t2 and kind in ('job_finalized', 'rejected'):
                self.assertEqual(kind, 'job_finalized', data)
                self.assertEqual(data.get('status'), 'completed', data)
                break
        self.assertIs(self.actors[-1], isolated_actor)
        self.assertEqual(main_state.read_bytes(), original_parked_bytes)

        # 换模型发起另一单轮带工具新对话同样一次成功，不报 agy_tui_session_model_changed。
        raw_other_model = self._submission([{'role': 'user', 'parts': [{'text': '换模型重开'}]}],
                                           messages=True, tools=True, client_cwd='/workspace')
        raw_other_model['model'] = 'gemini-3.8-flash-high'
        raw_other_model['native_model'] = 'MODEL_GEMINI_3_8_FLASH'
        raw_other_model['body']['tools'] = deepcopy(multi_tools)
        req_other = raw_other_model['request_id']
        self.owner.submit(raw_other_model)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == req_other and kind in ('job_finalized', 'rejected'):
                self.assertEqual(kind, 'job_finalized', data)
                self.assertEqual(data.get('status'), 'completed', data)
                break
        other_model_actor = self.actors[-1]
        self.assertNotEqual(other_model_actor.folder, parked_actor.folder)
        self.assertNotEqual(other_model_actor.folder, isolated_actor.folder)
        self.assertEqual(main_state.read_bytes(), original_parked_bytes)

        # 原停放批次的合法工具回填仍可命中 parked_tool 热恢复。
        self._finish(pending, 'parked_tool')
        self.assertEqual(self.actors[-1].db, parked_actor.db)

        # 2. 已过期停放 + Gemini（messages_history=False）单轮带工具请求正常隔离，第 2 轮复用隔离工作区。
        self.session = uuid4().hex * 2
        self._park([])
        scope_g = self._scope_hash()
        state_g = self.owner.sessions / scope_g / 'session.json'
        saved_g = json.loads(state_g.read_text(encoding='utf-8'))
        saved_g['parked_tool']['expires_at_ms'] = 0
        atomic_json(state_g, saved_g)
        gem_q = {'role': 'user', 'parts': [{'text': '过期停放后的Gemini单轮'}]}
        self._send([gem_q], messages=False, tools=True, client_cwd='/workspace')
        gem_actor = self.actors[-1]
        self.assertIsNone(gem_actor.previous)
        self._send([gem_q, ANSWER, {'role': 'user', 'parts': [{'text': 'Gemini第2轮'}]}],
                   messages=False, tools=True, client_cwd='/workspace')
        self.assertIs(self.actors[-1], gem_actor)

        # 3. 隔离工作区自身发起热工具续轮（_attach 公开 scope 核对）及再次停放后同文重开均正常工作。
        self.session = uuid4().hex * 2
        self._park([])
        nested_head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
        nested_backfill = [*nested_head, {'role': 'model', 'parts': [{'functionCall': deepcopy(CALL)}]}, REPLY]
        with patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 5):
            raw_hot = self._submission(nested_head, messages=True, tools=True)
            self.owner.submit(raw_hot)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == raw_hot['request_id'] and kind == 'native_event' and data.get('event', {}).get('native_tool_pending'):
                    break
            hot_actor = self.actors[-1]
            self.owner.finish_tools({
                'request_id': str(uuid4()),
                'previous_request_id': raw_hot['request_id'],
                'api_token_id': 3,
                'body': {'contents': deepcopy(nested_backfill)},
            }, Event())
            while True:
                kind, req, data = self.events.get(timeout=5)
                if kind in ('tools_finished', 'control_error'):
                    self.assertEqual(kind, 'tools_finished', data)
                    break
            child = self._submission(nested_backfill, messages=True, tools=True)
            child.update(previous_tool_attempt=raw_hot['request_id'], previous_tool_revision=self.revision,
                         credential_snapshot=deepcopy(raw_hot['credential_snapshot']))
            self.owner.submit(child)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == child['request_id'] and kind in ('job_finalized', 'rejected'):
                    self.assertEqual(kind, 'job_finalized', data)
                    self.assertEqual(data.get('status'), 'completed', data)
                    break
            self.assertIs(self.actors[-1], hot_actor)

        # 隔离工作区再次停放后同文重开继续成功，且最后一次隔离停放的回填仍命中 parked_tool 热恢复。
        nested_parked_diag = self._send(nested_head, messages=True, tools=True)
        self.assertEqual(nested_parked_diag.get('tool_park_reason'), 'hot_wait')
        nested_actor = self.actors[-1]
        nested_again = self._send(nested_head, messages=True, tools=True)
        self.assertEqual(nested_again.get('tool_park_reason'), 'hot_wait')
        self.assertNotEqual(self.actors[-1].folder, nested_actor.folder)
        latest_nested_actor = self.actors[-1]
        nested_resumed = self._send(nested_backfill, messages=True, tools=True)
        self.assertEqual(nested_resumed.get('checkpoint_resume'), 'parked_tool')
        self.assertEqual(self.actors[-1].db, latest_nested_actor.db)

    def test_parked_new_dialogue_guard_survives_parent_recovery_and_rotates_after_ready(self):
        """核对公开会话单轮防重指针在原停放恢复为 ready 后仍守住在途/未决/取消/崩溃防重，ready 后同文重开（含换系统词）轮换全新工作区且各自多轮独立路由，并守住负向安全边界。@return 无。"""
        # 1. P0-1a：隔离工作区 B 在途运行期间，即使原主会话 A 恢复为 ready，同文重试 X 仍报 agy_tui_session_busy（原厂仅写入 1 次）。
        self.session = uuid4().hex * 2
        pending = self._park([])
        entered = Event()
        release = Event()
        ask_calls = []
        orig_ask = FixtureActor.ask

        def gated_ask(actor, prompt, *args, **kwargs):
            """拦截目标单轮正文并挂起等待主会话恢复，统计真实写入次数。@param actor,prompt,args,kwargs 原参数。@return 合成答复。"""
            if prompt == '并发防重单轮':
                ask_calls.append(prompt)
                entered.set()
                self.assertTrue(release.wait(5))
            return orig_ask(actor, prompt, *args, **kwargs)

        x_row = [{'role': 'user', 'parts': [{'text': '并发防重单轮'}]}]
        with patch.object(FixtureActor, 'ask', gated_ask):
            raw_x = self._submission(x_row, messages=True, tools=True)
            req_x = raw_x['request_id']
            self.owner.submit(raw_x)
            self.assertTrue(entered.wait(5))
            # 主会话 A 在 B 仍在途期间收到原工具合法回填并恢复为 ready。
            self._finish(pending, 'parked_tool')
            with self.assertRaisesRegex(InputError, '^agy_tui_session_busy$'):
                self.owner.submit(self._submission(x_row, messages=True, tools=True))
            release.set()
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == req_x and kind == 'job_finalized':
                    self.assertEqual(data.get('status'), 'completed', data)
                    break
        self.assertEqual(len(ask_calls), 1)

        # 2. P0-1b / P0-1c / P0-1d：B 分别落盘 unresolved、cancelled 与崩溃遗留 phase='active' 后，
        #    主会话 A 恢复为 ready，再次重试 X 仍全部被拦截，原厂零新增写入。
        for mode, expected_code in (
            ('unresolved', 'agy_tui_session_uncertain'),
            ('cancelled', 'agy_tui_turn_cancelled'),
            ('active_crash', 'agy_tui_session_uncertain'),
        ):
            with self.subTest(guard_mode=mode):
                self.session = uuid4().hex * 2
                pending_m = self._park([])
                x_text = f'跨恢复防重-{mode}'
                x_body = [{'role': 'user', 'parts': [{'text': x_text}]}]
                write_count = []

                def failing_ask(actor, prompt, until, cancelled, *, before_write, **options):
                    """按场景模拟写后异常、写前取消或模拟写后强杀留 active。@return 合成答复。"""
                    if prompt == x_text:
                        write_count.append(prompt)
                        if mode == 'cancelled':
                            cancelled.set()
                            raise InputError('request_cancelled')
                        before_write()
                        raise InputError('request_deadline_exceeded')
                    return orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)

                with patch.object(FixtureActor, 'ask', failing_ask):
                    raw_m = self._submission(x_body, messages=True, tools=True)
                    req_m = raw_m['request_id']
                    self.owner.submit(raw_m)
                    while True:
                        kind, req, data = self.events.get(timeout=5)
                        if req == req_m and kind in ('job_finalized', 'rejected'):
                            break
                if mode == 'active_crash':
                    # 模拟进程被强杀未写 unresolved，仅留 B/session.json phase='active'。
                    scope_m = self._scope_hash()
                    full_key = tui_supervisor._history_key(x_body)
                    guard_file = self.owner.sessions / scope_m / 'parked-new-dialogue' / (full_key + '.json')
                    target_scope = json.loads(guard_file.read_text(encoding='utf-8'))['scope']
                    target_dir = self.owner.sessions / target_scope
                    for item in (target_dir / 'unresolved').glob('*.json'):
                        item.unlink()
                    atomic_json(target_dir / 'session.json', {'phase': 'active', 'model': 'gemini-3-flash'})
                # 主会话 A 恢复为 ready（parked_tool 消失）。
                self._finish(pending_m, 'parked_tool')
                # 重试同文 X 必须继续被防重指针拦截；且经 clear_work_copies 重启清理后仍保持拦截。
                with self.assertRaisesRegex(InputError, f'^{expected_code}$'):
                    self.owner.submit(self._submission(x_body, messages=True, tools=True))
                if mode == 'unresolved':
                    self.owner.close()
                    clear_work_copies(SimpleNamespace(_root=lambda row: self.root), {'generation': 1}, upgrade=False)
                    self._start(1)
                    with self.assertRaisesRegex(InputError, f'^{expected_code}$'):
                        self.owner.submit(self._submission(x_body, messages=True, tools=True))
                self.assertEqual(len(write_count), 1)

        # 3. P1-1：隔离工作区 B1 正常完成 ready 后，同文重开并更换系统词在全新工作区 B2 成功，
        #    不串入 B1 上下文也不报 agy_tui_system_prompt_session_changed，且 B1/B2 各自完整历史独立命中原工作区。
        self.session = uuid4().hex * 2
        self._park([])
        reopen_q = [{'role': 'user', 'parts': [{'text': '重复首轮正文'}]}]
        replies = iter(['B1专属回复', 'B2专属回复', 'B1续答', 'B2续答'])

        def distinct_ask(actor, prompt, until, cancelled, *, before_write, **options):
            """为连续两次同文重开返回不同模型正文以验证各自历史路由互不覆盖。@return 合成答复。"""
            answer = orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
            if prompt.startswith(('重复首轮正文', '继续B1', '继续B2')):
                answer['text'] = next(replies)
            return answer

        with (patch.object(system_prompt, '_rule', return_value=({}, 'a' * 64)),
              patch.object(FixtureActor, 'ask', distinct_ask)):
            raw_b1 = self._submission(reopen_q, messages=True, tools=True, client_cwd='/workspace')
            raw_b1['system_prompt_policy'] = system_prompt.default_policy()
            raw_b1['body']['systemInstruction'] = {'parts': [{'text': '系统词版本一'}]}
            req_b1 = raw_b1['request_id']
            self.owner.submit(raw_b1)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == req_b1 and kind in ('job_finalized', 'rejected'):
                    self.assertEqual(kind, 'job_finalized', data)
                    self.assertEqual(data.get('status'), 'completed', data)
                    break
            actor_b1 = self.actors[-1]
            self.assertIsNone(actor_b1.previous)

            raw_b2 = self._submission(reopen_q, messages=True, tools=True, client_cwd='/workspace')
            raw_b2['system_prompt_policy'] = system_prompt.default_policy()
            raw_b2['body']['systemInstruction'] = {'parts': [{'text': '系统词版本二'}]}
            req_b2 = raw_b2['request_id']
            self.owner.submit(raw_b2)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == req_b2 and kind in ('job_finalized', 'rejected'):
                    self.assertEqual(kind, 'job_finalized', data)
                    self.assertEqual(data.get('status'), 'completed', data)
                    break
            actor_b2 = self.actors[-1]
            self.assertIsNone(actor_b2.previous)
            self.assertIsNot(actor_b2, actor_b1)
            self.assertNotEqual(actor_b2.folder, actor_b1.folder)

            # B1 与 B2 的完整多轮历史均保留在 history-workspaces，分别精确复用 actor_b1 与 actor_b2 热进程（零新建进程）。
            actors_before_t2 = len(self.actors)
            raw_b1_t2 = self._submission(
                [*reopen_q, {'role': 'model', 'parts': [{'text': 'B1专属回复'}]}, {'role': 'user', 'parts': [{'text': '继续B1'}]}],
                messages=True, tools=True, client_cwd='/workspace')
            raw_b1_t2['system_prompt_policy'] = system_prompt.default_policy()
            raw_b1_t2['body']['systemInstruction'] = {'parts': [{'text': '系统词版本一'}]}
            self.owner.submit(raw_b1_t2)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == raw_b1_t2['request_id'] and kind in ('job_finalized', 'rejected'):
                    self.assertEqual(kind, 'job_finalized', data)
                    self.assertEqual(data.get('status'), 'completed', data)
                    break
            self.assertEqual(len(self.actors), actors_before_t2)
            self.assertTrue(actor_b1.prompts[-1].startswith('继续B1'), actor_b1.prompts)

            raw_b2_t2 = self._submission(
                [*reopen_q, {'role': 'model', 'parts': [{'text': 'B2专属回复'}]}, {'role': 'user', 'parts': [{'text': '继续B2'}]}],
                messages=True, tools=True, client_cwd='/workspace')
            raw_b2_t2['system_prompt_policy'] = system_prompt.default_policy()
            raw_b2_t2['body']['systemInstruction'] = {'parts': [{'text': '系统词版本二'}]}
            self.owner.submit(raw_b2_t2)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == raw_b2_t2['request_id'] and kind in ('job_finalized', 'rejected'):
                    self.assertEqual(kind, 'job_finalized', data)
                    self.assertEqual(data.get('status'), 'completed', data)
                    break
            self.assertEqual(len(self.actors), actors_before_t2)
            self.assertTrue(actor_b2.prompts[-1].startswith('继续B2'), actor_b2.prompts)

        # 4. 负向安全边界：原目录 cancelled 回执拦截、带历史前缀失配仍报 gemini_pending_history_mismatch、
        #    符号链接/损坏防重指针 fail-closed、以及线程启动失败原子回滚防重指针。
        self.session = uuid4().hex * 2
        self._park([])
        scope_neg = self._scope_hash()
        # 4a. 带非空历史且前缀不符仍严格报 gemini_pending_history_mismatch。
        bad_hist = [{'role': 'user', 'parts': [{'text': '错前文'}]}, ANSWER, {'role': 'user', 'parts': [{'text': '追问'}]}]
        with self.assertRaisesRegex(InputError, '^gemini_pending_history_mismatch$'):
            self.owner.submit(self._submission(bad_hist, messages=True, tools=True))
        # 4b. 原目录已存在 cancelled 回执时，单轮停放隔离不得绕过。
        blocked_row = [{'role': 'user', 'parts': [{'text': '原会话已取消文本'}]}]
        prompt_hash = hashlib.sha256('原会话已取消文本'.encode()).hexdigest()
        atomic_json(tui_supervisor.private_dir(self.owner.sessions / scope_neg / 'cancelled') / (prompt_hash + '.json'),
                    {'request_id': str(uuid4())})
        with self.assertRaisesRegex(InputError, '^agy_tui_turn_cancelled$'):
            self.owner.submit(self._submission(blocked_row, messages=True, tools=True))
        # 4c. 损坏与符号链接防重指针均 fail-closed 报 agy_tui_session_uncertain。
        corrupt_row = [{'role': 'user', 'parts': [{'text': '指针损坏文本'}]}]
        corrupt_key = tui_supervisor._history_key(corrupt_row)
        corrupt_file = tui_supervisor.private_dir(self.owner.sessions / scope_neg / 'parked-new-dialogue') / (corrupt_key + '.json')
        corrupt_file.write_text('{bad-json', encoding='utf-8')
        with self.assertRaisesRegex(InputError, '^agy_tui_session_uncertain$'):
            self.owner.submit(self._submission(corrupt_row, messages=True, tools=True))
        outside = self.root / 'outside-guard.json'
        outside.write_text(json.dumps({'scope': 'a' * 64}), encoding='utf-8')
        corrupt_file.unlink()
        corrupt_file.symlink_to(outside)
        with self.assertRaisesRegex(InputError, '^agy_tui_session_uncertain$'):
            self.owner.submit(self._submission(corrupt_row, messages=True, tools=True))
        # 4d. 线程启动失败时自动回滚防重指针，紧接着重试正常成功。
        rollback_row = [{'role': 'user', 'parts': [{'text': '线程启动回滚测试'}]}]
        with patch.object(tui_supervisor.threading.Thread, 'start', side_effect=RuntimeError('boom')):
            with self.assertRaisesRegex(InputError, '^agy_tui_start_failed$'):
                self.owner.submit(self._submission(rollback_row, messages=True, tools=True))
        rb_key = tui_supervisor._history_key(rollback_row)
        self.assertFalse((self.owner.sessions / scope_neg / 'parked-new-dialogue' / (rb_key + '.json')).exists())
        self._send(rollback_row, messages=True, tools=True)
        # 4e. 写前首输出超时取消自动清理防重指针，紧接着同文重试一次成功。
        timeout_row = [{'role': 'user', 'parts': [{'text': '写前首输出超时测试'}]}]

        def pre_write_timeout_ask(actor, prompt, until, cancelled, *, before_write, **options):
            """模拟尚未写入原厂即遭遇首输出超时取消。@return 合成答复。"""
            if prompt == '写前首输出超时测试':
                for job in list(self.owner.jobs.values()):
                    if job.value.get('body') is None and job.value.get('prompt_sha256') == hashlib.sha256(prompt.encode()).hexdigest():
                        job.value['first_output_timeout'] = True
                cancelled.set()
                raise InputError('request_cancelled')
            return orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)

        with patch.object(FixtureActor, 'ask', pre_write_timeout_ask):
            raw_to = self._submission(timeout_row, messages=True, tools=True)
            req_to = raw_to['request_id']
            self.owner.submit(raw_to)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == req_to and kind in ('job_finalized', 'rejected'):
                    self.assertEqual(kind, 'rejected', data)
                    break
        to_key = tui_supervisor._history_key(timeout_row)
        self.assertFalse((self.owner.sessions / scope_neg / 'parked-new-dialogue' / (to_key + '.json')).exists())
        self._send(timeout_row, messages=True, tools=True)

    def test_parked_single_turn_model_scope_guard_recoverable_tool_and_preturn_cleanup(self):
        """核对停放隔离的四项安全收紧：换模型专属目录防重（在途/取消/未决/崩溃）、隔离区热续失败冷恢复（双协议）、同问同答双模型路由隔离及写前拒绝清理指针。@return 无。"""
        from agy_runtime import pdf_render

        orig_ask = FixtureActor.ask
        orig_resume = FixtureActor.resume_tools
        alt_model = 'gemini-3.8-flash-high'
        alt_native = 'MODEL_GEMINI_3_8_FLASH'

        def wait_terminal(req_id):
            """等待指定请求的终态事件并返回 (kind, data)。@param req_id 请求编号。@return 事件元组。"""
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == req_id and kind in ('job_finalized', 'rejected'):
                    return kind, data

        def make_alt(contents, *, messages=True, tools=True, client_cwd='/workspace'):
            """构造切换至备用模型的请求载荷。@param contents 轮次内容。@return 提交字典。"""
            raw = self._submission(contents, messages=messages, tools=tools, client_cwd=client_cwd)
            raw['model'] = alt_model
            raw['native_model'] = alt_native
            return raw

        # 1. P0-1a：主会话 A 就绪后，换模型 M2 单轮进入 model_scope 挂起在途；随后主会话 A 停放，
        #    再以 M2 重试同文 X 必须拦截 agy_tui_session_busy（原厂仅写入 1 次）。
        self.session = uuid4().hex * 2
        self._send([QUESTION], messages=True, tools=True, client_cwd='/workspace')
        entered = Event()
        release = Event()
        m2_writes = []

        def hold_m2_ask(actor, prompt, *args, **kwargs):
            """挂起 M2 单轮以制造 model_scope 在途占用。@return 合成答复。"""
            if prompt.startswith('换模型在途单轮'):
                m2_writes.append(prompt)
                entered.set()
                self.assertTrue(release.wait(5))
            return orig_ask(actor, prompt, *args, **kwargs)

        m2_busy_q = [{'role': 'user', 'parts': [{'text': '换模型在途单轮'}]}]
        with patch.object(FixtureActor, 'ask', hold_m2_ask):
            raw_m2_busy = make_alt(m2_busy_q)
            self.owner.submit(raw_m2_busy)
            self.assertTrue(entered.wait(5))
            # 主会话 A 在 M2 仍在途期间进入工具停放态。
            self._park([QUESTION, ANSWER])
            with self.assertRaisesRegex(InputError, '^agy_tui_session_busy$'):
                self.owner.submit(make_alt(m2_busy_q))
            release.set()
            kind, data = wait_terminal(raw_m2_busy['request_id'])
            self.assertEqual((kind, data.get('status')), ('job_finalized', 'completed'))
        self.assertEqual(len(m2_writes), 1)

        # 2. P0-1b：model_scope 留存 cancelled / unresolved / active 崩溃态后主会话 A 停放，
        #    同模型同文重试全被拦截（零新增写入），仅 cancelled 态下的异文新单轮仍正常放行。
        for mode, expected_code in (
            ('cancelled', 'agy_tui_turn_cancelled'),
            ('unresolved', 'agy_tui_session_uncertain'),
            ('active_crash', 'agy_tui_session_uncertain'),
        ):
            with self.subTest(model_scope_guard=mode):
                self.session = uuid4().hex * 2
                self._send([QUESTION], messages=True, tools=True, client_cwd='/workspace')
                scope_m = self._scope_hash()
                model_scope = tui_supervisor._digest([scope_m, 'model', alt_model])
                x_text = f'换模型防重-{mode}'
                x_body = [{'role': 'user', 'parts': [{'text': x_text}]}]
                writes = []

                def fail_m2_ask(actor, prompt, until, cancelled, *, before_write, **options):
                    """在 model_scope 制造取消或写后超时。@return 合成答复。"""
                    if prompt.startswith(x_text):
                        writes.append(prompt)
                        if mode == 'cancelled':
                            cancelled.set()
                            raise InputError('request_cancelled')
                        before_write()
                        raise InputError('request_deadline_exceeded')
                    return orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)

                with patch.object(FixtureActor, 'ask', fail_m2_ask):
                    raw_fail = make_alt(x_body)
                    self.owner.submit(raw_fail)
                    wait_terminal(raw_fail['request_id'])
                if mode == 'active_crash':
                    target_dir = self.owner.sessions / model_scope
                    for item in (target_dir / 'unresolved').glob('*.json'):
                        item.unlink()
                    atomic_json(target_dir / 'session.json', {'phase': 'active', 'model': alt_model})
                # 主会话 A 随后停放，再试 M2 同文 X 仍必须核对 model_scope 并拦截。
                self._park([QUESTION, ANSWER])
                with self.assertRaisesRegex(InputError, f'^{expected_code}$'):
                    self.owner.submit(make_alt(x_body))
                self.assertEqual(len(writes), 1)
                if mode == 'cancelled':
                    # model_scope 仅留针对 X 的 cancelled 回执与空态，不同文新单轮 Y 应正常隔离执行成功。
                    raw_other = make_alt([{'role': 'user', 'parts': [{'text': '换模型异文新问题'}]}])
                    self.owner.submit(raw_other)
                    kind, data = wait_terminal(raw_other['request_id'])
                    self.assertEqual((kind, data.get('status')), ('job_finalized', 'completed'))

        # 3. P1-1：隔离工作区 B 发起工具轮，热续轮遇空白正文触发 recoverable_tool 签发 tool_history_ready=True，
        #    随后客户端按完整工具结果冷续重试（覆盖 Messages 与 Gemini 双协议），精准路由回 B 一次成功且 A 停放零破坏。
        def whitespace_resume(actor, results, until, cancelled, *, on_delivered, **options):
            """模拟原厂热续轮仅输出空白正文以触发 recoverable_tool。@return 空白答复。"""
            answer = orig_resume(actor, results, until, cancelled, on_delivered=on_delivered, **options)
            answer['text'] = '  \n\t '
            return answer

        for messages_mode in (True, False):
            with self.subTest(recoverable_messages=messages_mode):
                self.session = uuid4().hex * 2
                self._park([])
                scope_r = self._scope_hash()
                main_state = self.owner.sessions / scope_r / 'session.json'
                parked_bytes = main_state.read_bytes()
                head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
                backfill = [*head, {'role': 'model', 'parts': [{'functionCall': deepcopy(CALL)}]}, REPLY]

                with patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 5), \
                        patch.object(FixtureActor, 'resume_tools', whitespace_resume):
                    raw_hot = self._submission(head, messages=messages_mode, tools=True)
                    self.owner.submit(raw_hot)
                    while True:
                        kind, req, data = self.events.get(timeout=5)
                        if req == raw_hot['request_id'] and kind == 'native_event' and data.get('event', {}).get('native_tool_pending'):
                            break
                    isolated_folder = self.actors[-1].folder
                    self.owner.finish_tools({
                        'request_id': str(uuid4()),
                        'previous_request_id': raw_hot['request_id'],
                        'api_token_id': 3,
                        'body': {'contents': deepcopy(backfill)},
                    }, Event())
                    while True:
                        kind, req, data = self.events.get(timeout=5)
                        if kind in ('tools_finished', 'control_error'):
                            self.assertEqual(kind, 'tools_finished', data)
                            break
                    child = self._submission(backfill, messages=messages_mode, tools=True)
                    child.update(previous_tool_attempt=raw_hot['request_id'], previous_tool_revision=self.revision,
                                 credential_snapshot=deepcopy(raw_hot['credential_snapshot']))
                    self.owner.submit(child)
                    kind, data = wait_terminal(child['request_id'])
                    self.assertEqual(kind, 'job_finalized', data)
                    self.assertEqual(data.get('status'), 'error', data)
                    self.assertTrue(data.get('tool_history_ready'), data)

                # 冷续恢复完成前，原首轮公开防重指针必须继续拦截同文重试（防止重复发给原厂）。
                with self.assertRaisesRegex(InputError, '^agy_tui_session_uncertain$'):
                    self.owner.submit(self._submission(head, messages=messages_mode, tools=True))

                # 冷工具回执重试必须经 history-workspaces 路由回 isolated_folder 并恢复成功，而非落回停放主目录报 409。
                raw_cold = self._submission(backfill, messages=messages_mode, tools=True)
                self.owner.submit(raw_cold)
                kind, data = wait_terminal(raw_cold['request_id'])
                self.assertEqual((kind, data.get('status')), ('job_finalized', 'completed'), data)
                self.assertEqual(self.actors[-1].folder.parents[1], isolated_folder)
                self.assertEqual(json.loads((isolated_folder / 'session.json').read_text(encoding='utf-8')).get('phase'), 'ready')
                self.assertEqual(main_state.read_bytes(), parked_bytes)
                # 精确冷续恢复成功后，公开防重指针已解除（隔离目录既有 unresolved 回执不被删除），再次同文重开不持续 409。
                head_guard_key = tui_supervisor._history_key(head)
                guard_file = self.owner.sessions / scope_r / 'parked-new-dialogue' / (head_guard_key + '.json')
                self.assertFalse(guard_file.exists())
                self.assertTrue(list((isolated_folder / 'unresolved').glob('*.json')))
                raw_reopen = self._submission(head, messages=messages_mode, tools=True)
                self.owner.submit(raw_reopen)
                kind, data = wait_terminal(raw_reopen['request_id'])
                self.assertEqual((kind, data.get('status')), ('job_finalized', 'completed'), data)
                self.assertNotEqual(self.actors[-1].folder, isolated_folder)
                self.assertEqual(main_state.read_bytes(), parked_bytes)
                # 同代经 clear_work_copies 重启后再次同文重开依然正常成功，无陈旧指针复燃。
                if messages_mode:
                    self.owner.close()
                    clear_work_copies(SimpleNamespace(_root=lambda row: self.root), {'generation': 1}, upgrade=False)
                    self._start(1)
                    raw_after_restart = self._submission(head, messages=messages_mode, tools=True)
                    self.owner.submit(raw_after_restart)
                    kind, data = wait_terminal(raw_after_restart['request_id'])
                    self.assertEqual((kind, data.get('status')), ('job_finalized', 'completed'), data)

        # 4. P1-2：主会话停放期间，两个不同模型对完全相同的首轮问题返回完全相同的回复正文；
        #    随后两模型各自第 2 轮续问分别命中对应模型工作区（零新建进程、绝不报 model_changed），且兼容旧无模型路由键回退。
        self.session = uuid4().hex * 2
        self._park([])
        scope_m2 = self._scope_hash()
        same_q = {'role': 'user', 'parts': [{'text': '双模型同问首轮'}]}
        same_a = {'role': 'model', 'parts': [{'text': '完全一致的首轮回复'}]}

        def identical_ask(actor, prompt, until, cancelled, *, before_write, **options):
            """为双模型首轮返回完全一致的正文，制造历史摘要碰撞场景。@return 合成答复。"""
            answer = orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
            if prompt.startswith('双模型同问首轮'):
                answer['text'] = '完全一致的首轮回复'
            return answer

        with patch.object(FixtureActor, 'ask', identical_ask):
            raw_m1_t1 = self._submission([same_q], messages=True, tools=True, client_cwd='/workspace')
            self.owner.submit(raw_m1_t1)
            self.assertEqual(wait_terminal(raw_m1_t1['request_id'])[1].get('status'), 'completed')
            actor_m1 = self.actors[-1]

            raw_m2_t1 = make_alt([same_q])
            self.owner.submit(raw_m2_t1)
            self.assertEqual(wait_terminal(raw_m2_t1['request_id'])[1].get('status'), 'completed')
            actor_m2 = self.actors[-1]
            self.assertNotEqual(actor_m1.folder, actor_m2.folder)

            actors_before = len(self.actors)
            raw_m1_t2 = self._submission(
                [same_q, same_a, {'role': 'user', 'parts': [{'text': 'M1专属续问'}]}],
                messages=True, tools=True, client_cwd='/workspace',
            )
            self.owner.submit(raw_m1_t2)
            kind, data = wait_terminal(raw_m1_t2['request_id'])
            self.assertEqual((kind, data.get('status')), ('job_finalized', 'completed'), data)
            self.assertEqual(len(self.actors), actors_before)
            self.assertTrue(actor_m1.prompts[-1].startswith('M1专属续问'), actor_m1.prompts)

            raw_m2_t2 = make_alt([same_q, same_a, {'role': 'user', 'parts': [{'text': 'M2专属续问'}]}])
            self.owner.submit(raw_m2_t2)
            kind, data = wait_terminal(raw_m2_t2['request_id'])
            self.assertEqual((kind, data.get('status')), ('job_finalized', 'completed'), data)
            self.assertEqual(len(self.actors), actors_before)
            self.assertTrue(actor_m2.prompts[-1].startswith('M2专属续问'), actor_m2.prompts)

            # 验证旧版无模型路由键回退兼容及模型归属校验：仅保留手工构造的无模型 <key>.json 时，
            # 同模型可查回 actor_m2，异模型必须跳过该旧路由回退主工作区而不误撞 model_changed。
            hist_key = tui_supervisor._history_key([same_q, same_a])
            routes_dir = self.owner.sessions / scope_m2 / 'history-workspaces'
            model_route = routes_dir / (tui_supervisor._digest(['model', alt_model, hist_key]) + '.json')
            m1_route = routes_dir / (tui_supervisor._digest(['model', 'gemini-3-flash', hist_key]) + '.json')
            legacy_route = routes_dir / (hist_key + '.json')
            self.assertTrue(model_route.is_file())
            self.assertFalse(legacy_route.exists())
            model_route.unlink()
            m1_route.unlink()
            atomic_json(legacy_route, {'scope': actor_m2.folder.name})
            self.assertEqual(
                self.owner._history_workspace(scope_m2, [same_q, same_a], messages=True, model=alt_model),
                actor_m2.folder.name,
            )
            self.assertEqual(
                self.owner._history_workspace(scope_m2, [same_q, same_a], messages=True, model='gemini-3-flash'),
                scope_m2,
            )

        # 5. Round 2 P1-1：Gemini 协议双模型与同模型双向停放恢复（相同问题与工具参数、不同调用 ID）：
        #    隔离工作区的无 ID 归一化路由（及历史遗留无模型路由）均不得抢占主工作区原停放回填，且两工作区均可独立热恢复。
        for same_model_mode in (False, True):
            with self.subTest(gemini_dual_park_same_model=same_model_mode):
                self.session = uuid4().hex * 2
                scope_gp = self._scope_hash()
                call_a = {'id': 'call-main-a', 'name': 'Read', 'args': {'path': 'a.txt'}}
                call_b = {'id': 'call-iso-b', 'name': 'Read', 'args': {'path': 'a.txt'}}
                call_iter = iter([call_a, call_b])

                def distinct_id_ask(actor, prompt, until, cancelled, *, before_write, **options):
                    """为主停放与隔离停放分别签发相同参数但不同 ID 的工具调用。@return 合成答复。"""
                    answer = orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)
                    if answer.get('calls'):
                        picked = deepcopy(next(call_iter))
                        answer['calls'] = [picked]
                        actor.caller.batch['calls'] = [deepcopy(picked)]
                    return answer

                gem_head = [{'role': 'user', 'parts': [{'text': '读取'}]}]
                with patch.object(FixtureActor, 'ask', distinct_id_ask):
                    # 5a. 主工作区 A（gemini-3-flash）在 Gemini 协议下停放 call-main-a。
                    diag_a = self._send(gem_head, messages=False, tools=True)
                    self.assertEqual(diag_a.get('tool_park_reason'), 'hot_wait')
                    actor_a = self.actors[-1]

                    # 5b. 隔离工作区 B（切换 alt_model 或同模型）发相同首轮，停放 call-iso-b。
                    raw_b = (self._submission(gem_head, messages=False, tools=True)
                             if same_model_mode else make_alt(gem_head, messages=False, tools=True, client_cwd=None))
                    self.owner.submit(raw_b)
                    kind_b, data_b = wait_terminal(raw_b['request_id'])
                    self.assertEqual((kind_b, data_b.get('status')), ('job_finalized', 'completed'), data_b)
                    actor_b = self.actors[-1]
                    self.assertNotEqual(actor_b.folder, actor_a.folder)

                # 在异模型场景下额外植入旧版无模型归一化路由指向 B，核实模型归属校验仍不让 B 抢占 A。
                if not same_model_mode:
                    gem_fuzzy = tui_supervisor._parked_prefix_key(
                        [*gem_head, {'role': 'model', 'parts': [{'functionCall': call_b}]}], messages=False,
                    )
                    atomic_json(
                        tui_supervisor.private_dir(self.owner.sessions / scope_gp / 'history-workspaces')
                        / (gem_fuzzy + '.json'),
                        {'scope': actor_b.folder.name},
                    )

                backfill_a = [
                    *gem_head,
                    {'role': 'model', 'parts': [{'functionCall': deepcopy(call_a)}]},
                    {'role': 'user', 'parts': [{'functionResponse': {'id': 'call-main-a', 'name': 'Read', 'response': {'content': '主库内容'}}}]},
                ]
                backfill_b = [
                    *gem_head,
                    {'role': 'model', 'parts': [{'functionCall': deepcopy(call_b)}]},
                    {'role': 'user', 'parts': [{'functionResponse': {'id': 'call-iso-b', 'name': 'Read', 'response': {'content': '隔离库内容'}}}]},
                ]

                # 5c. 主工作区 A 携带 call-main-a 回填必须精准命中 A 热恢复，绝不误路由至 B。
                diag_res_a = self._send(backfill_a, messages=False, tools=True)
                self.assertEqual(diag_res_a.get('checkpoint_resume'), 'parked_tool')
                self.assertEqual(self.actors[-1].db, actor_a.db)

                # 5d. 隔离工作区 B 携带 call-iso-b 回填必须精准命中 B 热恢复（双模型与同模型均成立）。
                raw_res_b = (self._submission(backfill_b, messages=False, tools=True)
                             if same_model_mode else make_alt(backfill_b, messages=False, tools=True, client_cwd=None))
                self.owner.submit(raw_res_b)
                kind_rb, data_rb = wait_terminal(raw_res_b['request_id'])
                self.assertEqual((kind_rb, data_rb.get('status')), ('job_finalized', 'completed'), data_rb)
                self.assertEqual(data_rb.get('tui_diagnostic', {}).get('checkpoint_resume'), 'parked_tool')
                self.assertEqual(self.actors[-1].db, actor_b.db)

        # 6. P2-1：停放隔离单轮在进入 _turn() 之前因 PDF 展开失败走写前拒绝返回，
        #    _execute() finally 必须立即清理 parked-new-dialogue 指针不留孤立文件。
        self.session = uuid4().hex * 2
        self._park([])
        scope_p = self._scope_hash()
        main_state_p = self.owner.sessions / scope_p / 'session.json'
        parked_bytes_p = main_state_p.read_bytes()
        pdf_row = [{'role': 'user', 'parts': [
            {'text': '坏PDF写前拒绝测试'},
            {'inlineData': {'mimeType': 'application/pdf', 'data': base64.b64encode(b'%PDF-corrupt').decode('ascii')}},
        ]}]
        with patch.object(pdf_render, 'expand_current_media', side_effect=InputError('invalid_gemini_media')):
            raw_pdf = self._submission(pdf_row, messages=True, tools=True)
            self.owner.submit(raw_pdf)
            kind, data = wait_terminal(raw_pdf['request_id'])
            self.assertEqual(kind, 'rejected', data)
            self.assertTrue(data.get('before_send'), data)
            self.assertEqual(data.get('code'), 'invalid_gemini_media')
        guard_dir_p = self.owner.sessions / scope_p / 'parked-new-dialogue'
        self.assertFalse(list(guard_dir_p.glob('*.json')) if guard_dir_p.exists() else [])
        self.assertEqual(main_state_p.read_bytes(), parked_bytes_p)

    def test_first_turn_no_tools_side_query_does_not_block_or_pollute_main_tools_turn(self):
        """首轮无工具侧路先到时不阻断带工具主首轮、不经 mcp_upgrade 污染主对话，且双向保留同文互斥、崩溃 active 防重与纯文本热复用。@return 无。"""
        def wait_req(target_id):
            deadline_at = time.monotonic() + 5
            stashed = []
            try:
                while time.monotonic() < deadline_at:
                    kind, req, data = self.events.get(timeout=max(0.05, deadline_at - time.monotonic()))
                    if req == target_id and kind in ('job_finalized', 'rejected'):
                        return kind, data
                    stashed.append((kind, req, data))
            finally:
                for item in stashed:
                    self.events.put(item)
            self.fail(f'请求 {target_id} 未在 5 秒内收口')

        # 1. 并发竞态：无工具单轮 A 先占主 scope 且未结束，带工具主首轮 B（不同正文）并行完成，零 409、零 mcp_upgrade，B 第 2 轮复用热进程。
        self.session = uuid4().hex * 2
        side_entered, release_side = Event(), Event()
        main_entered, release_main = Event(), Event()
        orig_ask = FixtureActor.ask

        def gated_ask(actor, prompt, *args, **kwargs):
            if prompt.startswith('侧路标题请求'):
                side_entered.set()
                release_side.wait(5)
            elif prompt.startswith('主对话工具任务'):
                main_entered.set()
                release_main.wait(5)
            return orig_ask(actor, prompt, *args, **kwargs)

        side_q = {'role': 'user', 'parts': [{'text': '侧路标题请求'}]}
        main_q = {'role': 'user', 'parts': [{'text': '主对话工具任务'}]}
        with patch.object(FixtureActor, 'ask', gated_ask):
            raw_side = self._submission([side_q], messages=True, tools=False, client_cwd='/workspace')
            self.owner.submit(raw_side)
            self.assertTrue(side_entered.wait(2))

            # 同文（与在途无工具 A 相同正文）带工具请求必须被公开会话双向互斥拒绝。
            raw_dup_tools = self._submission([side_q], messages=True, tools=True, client_cwd='/workspace')
            with self.assertRaisesRegex(InputError, 'agy_tui_session_busy'):
                self.owner.submit(raw_dup_tools)

            # 异文带工具主首轮 B 并行启动成功，不触发 409。
            raw_main = self._submission([main_q], messages=True, tools=True, client_cwd='/workspace')
            self.owner.submit(raw_main)
            self.assertTrue(main_entered.wait(2))

            # 同文（与在途工具隔离区 B 相同正文）无工具侧路同样被双向互斥拒绝。
            raw_dup_side = self._submission([main_q], messages=True, tools=False, client_cwd='/workspace')
            with self.assertRaisesRegex(InputError, 'agy_tui_session_busy'):
                self.owner.submit(raw_dup_side)

            release_main.set()
            kind_m, data_m = wait_req(raw_main['request_id'])
            self.assertEqual((kind_m, data_m.get('status')), ('job_finalized', 'completed'), data_m)
            self.assertIsNone(data_m.get('tui_diagnostic', {}).get('history_seed_reason'))
            main_actor = next(actor for actor in self.actors if any(p.startswith('主对话工具任务') for p in actor.prompts))
            self.assertIsNone(main_actor.seed)

            release_side.set()
            kind_s, data_s = wait_req(raw_side['request_id'])
            self.assertEqual((kind_s, data_s.get('status')), ('job_finalized', 'completed'), data_s)

        # B 第 2 轮经 history-workspaces 直接命中 main_actor 热进程，零冷灌。
        main_t2 = [main_q, ANSWER, {'role': 'user', 'parts': [{'text': '继续第 2 轮'}]}]
        diag_t2 = self._send(main_t2, messages=True, tools=True, client_cwd='/workspace')
        self.assertIsNone(diag_t2.get('history_seed_reason'))
        self.assertTrue(any(p.startswith('继续第 2 轮') for p in main_actor.prompts))

        # 纯文本多轮：A 的第 2 轮（带历史）仍命中主 scope 热进程。
        side_actor = next(actor for actor in self.actors if any(p.startswith('侧路标题请求') for p in actor.prompts))
        side_t2 = [side_q, ANSWER, {'role': 'user', 'parts': [{'text': '纯文本第 2 轮'}]}]
        diag_st2 = self._send(side_t2, messages=True, tools=False, client_cwd='/workspace')
        self.assertIsNone(diag_st2.get('history_seed_reason'))
        self.assertTrue(any(p.startswith('纯文本第 2 轮') for p in side_actor.prompts))

        # 2. 先后到达：A（无工具）已完成后写为 ready(inherit_mcp=False)，随后带工具新首轮 B 到达，零 mcp_upgrade 历史污染。
        self.session = uuid4().hex * 2
        seq_side_q = {'role': 'user', 'parts': [{'text': '先完成的无工具侧路'}]}
        seq_main_q = {'role': 'user', 'parts': [{'text': '后到的带工具首轮'}]}
        self._send([seq_side_q], messages=True, tools=False, client_cwd='/workspace')
        actors_before = len(self.actors)
        diag_seq = self._send([seq_main_q], messages=True, tools=True, client_cwd='/workspace')
        self.assertIsNone(diag_seq.get('history_seed_reason'))
        seq_main_actor = self.actors[actors_before]
        self.assertIsNone(seq_main_actor.seed)
        self.assertEqual(len(seq_main_actor.prompts), 1)
        self.assertTrue(seq_main_actor.prompts[0].startswith('后到的带工具首轮'))
        # B 的第 2 轮复用该工具热进程。
        self._send([seq_main_q, ANSWER, {'role': 'user', 'parts': [{'text': '先后场景第 2 轮'}]}],
                   messages=True, tools=True, client_cwd='/workspace')
        self.assertTrue(any(p.startswith('先后场景第 2 轮') for p in seq_main_actor.prompts))

        # 3. 崩溃遗留 phase=active 跨工作区防重：工具隔离工作区遗留 active 时，同文无工具重试被拒，异文无工具正常放行。
        self.session = uuid4().hex * 2
        scope_crash = self._scope_hash()
        tools_scope_crash = tui_supervisor._digest([scope_crash, 'tools', 'gemini-3-flash'])
        crashed_text = '崩溃前正在执行的任务'
        crashed_prompt_sha = hashlib.sha256(crashed_text.encode()).hexdigest()
        crashed_plain_key = tui_supervisor._history_key([{'role': 'user', 'parts': [{'text': crashed_text}]}])
        atomic_json(
            tui_supervisor.private_dir(self.owner.sessions / tools_scope_crash) / 'session.json',
            {
                'phase': 'active',
                'model': 'gemini-3-flash',
                'kernel': tui_supervisor.BUILTIN,
                'workspace': None,
                'request_id': str(uuid4()),
                'prompt_sha256': crashed_prompt_sha,
                'plain_input_key': crashed_plain_key,
            },
        )
        # 无论是否带工具，同文重试都必须被 agy_tui_session_uncertain 拦截。
        for with_tools in (False, True):
            with self.subTest(crash_tools_scope=with_tools):
                with self.assertRaisesRegex(InputError, 'agy_tui_session_uncertain'):
                    self._send([{'role': 'user', 'parts': [{'text': crashed_text}]}],
                               messages=True, tools=with_tools)
        # 异文无工具侧路不受误伤，可在主 scope 正常完成。
        diag_unrelated = self._send([{'role': 'user', 'parts': [{'text': '完全无关的新侧路'}]}],
                                    messages=True, tools=False)
        self.assertIsNone(diag_unrelated.get('history_seed_reason'))

        # 4. P0-1：主会话用 M1，切模型 M2 在 model_scope 遗留 unresolved/active 后，M1 无工具占锁时重试 M2 带工具同文必须被拦。
        self.session = uuid4().hex * 2
        scope_ms = self._scope_hash()
        alt_model = 'gemini-3.8-flash-high'
        model_scope_ms = tui_supervisor._digest([scope_ms, 'model', alt_model])
        ms_text = '切模型后未决的原问题'
        ms_sha = hashlib.sha256(ms_text.encode()).hexdigest()
        atomic_json(
            tui_supervisor.private_dir(self.owner.sessions / model_scope_ms / 'unresolved') / (ms_sha + '.json'),
            {'request_id': str(uuid4())},
        )
        m1_entered, m1_release = Event(), Event()

        def hold_m1(actor, prompt, *args, **kwargs):
            if prompt.startswith('M1占锁侧路'):
                m1_entered.set()
                m1_release.wait(5)
            return orig_ask(actor, prompt, *args, **kwargs)

        with patch.object(FixtureActor, 'ask', hold_m1):
            raw_m1 = self._submission([{'role': 'user', 'parts': [{'text': 'M1占锁侧路'}]}],
                                      messages=True, tools=False, client_cwd='/workspace')
            self.owner.submit(raw_m1)
            self.assertTrue(m1_entered.wait(2))
            raw_m2 = self._submission([{'role': 'user', 'parts': [{'text': ms_text}]}],
                                      messages=True, tools=True, client_cwd='/workspace')
            raw_m2['model'] = alt_model
            try:
                with self.assertRaisesRegex(InputError, 'agy_tui_session_uncertain'):
                    self.owner.submit(raw_m2)
            finally:
                m1_release.set()
                wait_req(raw_m1['request_id'])

    def _populate_transcripts_and_chunks(self, actor, suffix_line):
        """在模拟原生工作区写入真实三份转录与 1.6.1 分片镜像，供回滚截断与分片清理实测。
        @param actor 模拟 CLI 实例。@param suffix_line 本轮追加的文本行。
        @return (transcript, compact, full, chunks_dir)。
        """
        brain = actor.home / interactive.TRANSCRIPT / actor.resume
        logs = brain / '.system_generated/logs'
        chunks = logs / 'chunks'
        chunks.mkdir(parents=True, exist_ok=True)
        transcript = brain / 'transcript.jsonl'
        compact = logs / 'transcript.jsonl'
        full = logs / 'transcript_full.jsonl'
        for path in (transcript, compact, full):
            with path.open('a', encoding='utf-8') as stream:
                stream.write(suffix_line + '\n')
        (chunks / f'{suffix_line}.chunk').write_text(suffix_line, encoding='utf-8')
        return transcript, compact, full, chunks

    def test_pre_turn_queue_cancel_with_timeout_flag_emits_before_send_rejected(self):
        """在 _wait_for_worker_slot 排队阶段收到带 first_output_timeout 的取消须签发 rejected(before_send=True)，且不落 cancelled 墓碑。@return 无。"""
        self.owner.close()
        self.owner = tui_supervisor.TuiSupervisor(dict(
            account_id=14, environment_id='1' * 32, environment_generation=1,
            source_sha256=interactive.SOURCE_SHA, memory_mib=0, proxy_url='', max_workers=1,
            work_root=str(self.root / 'work'), binary_path=str(self.root / 'binary'),
            session_root=str(self.root / 'runtime/native/agy-tui-sessions' / self.revision)))
        self.owner.revision = self.revision
        self.owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
        self.owner.emit = lambda kind, req=None, **kw: self.events.put((kind, req, kw))

        hold = Event()
        entered_first = Event()
        orig_ask = FixtureActor.ask

        def slow_first(actor, prompt, until, cancelled, *, before_write, **options):
            if prompt == '占满单工位':
                before_write()
                entered_first.set()
                hold.wait(5)
                return dict(session=actor.resume, step=1, user_step=0, text='一', usage={}, worker_id='w1')
            return orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)

        with patch.object(FixtureActor, 'ask', slow_first):
            first = self._submission([{'role': 'user', 'parts': [{'text': '占满单工位'}]}], messages=True)
            first['client_session'] = '1' * 64
            self.owner.submit(first)
            self.assertTrue(entered_first.wait(3))

            queued = self._submission([{'role': 'user', 'parts': [{'text': '排队中被断连取消'}]}], messages=True)
            queued['client_session'] = '2' * 64
            self.owner.submit(queued)
            time.sleep(0.05)
            self.assertTrue(self.owner.cancel(queued['request_id'], 3, first_output_timeout=True))
            ev_kind = ev_data = None
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == queued['request_id'] and kind in ('rejected', 'job_finalized'):
                    ev_kind, ev_data = kind, data
                    break
            hold.set()
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == first['request_id'] and kind == 'job_finalized':
                    break
        self.assertEqual(ev_kind, 'rejected', ev_data)
        self.assertEqual(ev_data.get('code'), 'request_cancelled')
        self.assertTrue(ev_data.get('before_send'), ev_data)
        retry = self._submission([{'role': 'user', 'parts': [{'text': '排队中被断连取消'}]}], messages=True)
        retry['client_session'] = '2' * 64
        self.owner.submit(retry)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == retry['request_id'] and kind in ('rejected', 'job_finalized'):
                self.assertEqual(kind, 'job_finalized', data)
                self.assertEqual(data.get('status'), 'completed', data)
                break

    def test_rollback_recovers_after_post_write_disconnect_completed_turn(self):
        """复刻线上 e8ef4c63 → db28f338：Turn 2 写后断连完成并推进原生库，Turn 3 携 Turn 1 历史改问时无损回滚并复用原会话与检查点。@return 无。"""
        q1 = {'role': 'user', 'parts': [{'text': '第一轮问题'}]}
        q2 = {'role': 'user', 'parts': [{'text': '断连未收到的第二轮'}]}
        q3 = {'role': 'user', 'parts': [{'text': '啥进度了'}]}
        scope = self._scope_hash()
        folder = self.owner.sessions / scope

        self._send([q1], messages=True, tools=True, client_cwd='/workspace')
        actor1 = self.actors[-1]
        conv_id = actor1.resume
        t1, c1, f1, chunks = self._populate_transcripts_and_chunks(actor1, 'turn-1')
        t1_size, c1_size, f1_size = t1.stat().st_size, c1.stat().st_size, f1.stat().st_size

        self._send([q1, ANSWER, q2], messages=True, tools=True, client_cwd='/workspace')
        self._populate_transcripts_and_chunks(actor1, 'turn-2-unseen-by-client')
        with closing(sqlite3.connect(actor1.db)) as db:
            steps_after_t2 = [r[0] for r in db.execute('SELECT idx FROM steps ORDER BY idx').fetchall()]
        self.assertEqual(steps_after_t2, [0, 1, 2])
        self.assertTrue((folder / 'rollback' / 'restore.json').is_file())

        observed_before_ask = {}
        orig_ask = FixtureActor.ask

        def inspect_before_turn3(actor, prompt, until, cancelled, *, before_write, **options):
            if prompt == '啥进度了':
                with closing(sqlite3.connect(actor.db)) as db:
                    observed_before_ask['steps'] = [r[0] for r in db.execute('SELECT idx FROM steps ORDER BY idx').fetchall()]
                observed_before_ask['sizes'] = (t1.stat().st_size, c1.stat().st_size, f1.stat().st_size)
                observed_before_ask['chunks_exists'] = chunks.exists()
                observed_before_ask['previous'] = deepcopy(actor.previous)
                observed_before_ask['seed'] = actor.seed
            return orig_ask(actor, prompt, until, cancelled, before_write=before_write, **options)

        with patch.object(FixtureActor, 'ask', inspect_before_turn3):
            diag = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace')

        self.assertFalse(actor1.alive(), '回滚前必须先关闭旧热进程')
        self.assertIsNone(observed_before_ask['seed'], '命中回滚不得走冷导入 native_history')
        self.assertEqual(observed_before_ask['previous']['session'], conv_id, '必须原地复用原原生 conversation_id')
        self.assertEqual(observed_before_ask['previous']['step'], 1, 'chosen 元组必须同步切回 Turn 1 检查点')
        self.assertEqual(observed_before_ask['steps'], [0, 1], 'SQLite 必须已回滚移除 Turn 2 步骤')
        self.assertEqual(observed_before_ask['sizes'], (t1_size, c1_size, f1_size), '三份转录必须精确截断回 Turn 1')
        self.assertFalse(observed_before_ask['chunks_exists'], '1.6.1 chunks 分片镜像必须已清除')
        self.assertEqual(diag.get('checkpoint_resume'), 'rollback', diag)
        self.assertEqual(self.actors[-1].resume, conv_id)

    def test_rollback_recovers_after_client_disconnected_parked_tool(self):
        """复刻线上 b143502c：断连停放工具后，无 functionResponse 改问走回滚恢复；带合法 functionResponse 仍走正常停放续轮。@return 无。"""
        q1 = {'role': 'user', 'parts': [{'text': '先聊一轮'}]}
        q_tool = {'role': 'user', 'parts': [{'text': '读取'}]}
        q_new = {'role': 'user', 'parts': [{'text': '改发新问题'}]}

        self._send([q1], messages=True, tools=True, client_cwd='/workspace')
        conv_a = self.actors[-1].resume
        self._populate_transcripts_and_chunks(self.actors[-1], 'turn-1-a')
        self._send([q1, ANSWER, q_tool], messages=True, tools=True, client_cwd='/workspace')
        scope_a = self._scope_hash()
        state_parked = json.loads((self.owner.sessions / scope_a / 'session.json').read_text())
        self.assertIn('parked_tool', state_parked)
        self.assertTrue((self.owner.sessions / scope_a / 'rollback' / 'restore.json').is_file())

        diag = self._send([q1, ANSWER, q_new], messages=True, tools=True, client_cwd='/workspace')
        self.assertEqual(diag.get('checkpoint_resume'), 'rollback', diag)
        self.assertIsNone(self.actors[-1].seed)
        self.assertEqual(self.actors[-1].resume, conv_a)

        self.session = 'e' * 64
        self._send([q1], messages=True, tools=True, client_cwd='/workspace')
        self._send([q1, ANSWER, q_tool], messages=True, tools=True, client_cwd='/workspace')
        # P1-2：有效停放检查点期间收到带 Turn 1 历史的无工具 Messages 侧路时，绝不可覆写停放检查点；
        # 随后真实的 functionResponse 回填必须仍按 parked_tool 正常恢复。
        scope_b = self._scope_hash()
        parked_before = (self.owner.sessions / scope_b / 'session.json').read_bytes()
        with self.assertRaisesRegex(InputError, '^gemini_pending_history_mismatch$'):
            self.owner.submit(self._submission([q1, ANSWER, q_new], messages=True, tools=False, client_cwd='/workspace'))
        self.assertEqual((self.owner.sessions / scope_b / 'session.json').read_bytes(), parked_before)
        call_turn = {'role': 'model', 'parts': [{'functionCall': CALL}]}
        diag_b = self._send([q1, ANSWER, q_tool, call_turn, REPLY], messages=True, tools=True, client_cwd='/workspace')
        self.assertEqual(diag_b.get('checkpoint_resume'), 'parked_tool', diag_b)

    def test_rollback_preserves_timed_out_input_and_guards(self):
        """回滚不得覆盖 timed_out_input 既有恢复优先级，且严格遵守 cancelled/、unresolved/、recovery- 与系统词变更拦截。@return 无。"""
        q1 = {'role': 'user', 'parts': [{'text': '首轮基线'}]}
        q2 = {'role': 'user', 'parts': [{'text': '第二轮推进'}]}
        q3 = {'role': 'user', 'parts': [{'text': '第三轮改问'}]}
        scope = self._scope_hash()
        folder = self.owner.sessions / scope

        self._send([q1], messages=True, tools=True, client_cwd='/workspace')
        self._send([q1, ANSWER, q2], messages=True, tools=True, client_cwd='/workspace')
        self.assertTrue((folder / 'rollback' / 'restore.json').is_file())

        blocked_hash = hashlib.sha256('第三轮改问'.encode()).hexdigest()
        atomic_json(tui_supervisor.private_dir(folder / 'cancelled') / (blocked_hash + '.json'), {'request_id': str(uuid4())})
        with self.assertRaisesRegex(InputError, '^agy_tui_turn_cancelled$'):
            self.owner.submit(self._submission([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace'))
        (folder / 'cancelled' / (blocked_hash + '.json')).unlink()

        atomic_json(tui_supervisor.private_dir(folder / 'unresolved') / (blocked_hash + '.json'), {'request_id': str(uuid4())})
        with self.assertRaisesRegex(InputError, '^agy_tui_session_uncertain$'):
            self.owner.submit(self._submission([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace'))
        (folder / 'unresolved' / (blocked_hash + '.json')).unlink()

        recovery_key = 'recovery-' + tui_supervisor._history_key([q3])
        atomic_json(tui_supervisor.private_dir(folder / 'unresolved') / (recovery_key + '.json'), {'request_id': str(uuid4())})
        with self.assertRaisesRegex(InputError, '^agy_tui_session_uncertain$'):
            self.owner.submit(self._submission([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace'))
        (folder / 'unresolved' / (recovery_key + '.json')).unlink()

        changed_sys = self._submission([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace')
        changed_sys['system_prompt_policy'] = system_prompt.default_policy()
        changed_sys['body']['systemInstruction'] = {'parts': [{'text': '全新篡改系统词'}]}
        with patch.object(system_prompt, '_rule', return_value=({}, 'a' * 64)):
            with self.assertRaisesRegex(InputError, '^agy_tui_system_prompt_session_changed$'):
                self.owner.submit(changed_sys)

        # P2-1：构造真实可恢复的 timed_out_input，验证同文重放按 agy_tui_text_timeout_replay 拦截、
        # 新问题按 _text_timeout_history 携带原超时输入冷恢复（而非被 rollback 覆盖）。
        state_path = folder / 'session.json'
        saved_state = json.loads(state_path.read_text())
        saved_state['phase'] = 'empty'
        saved_state['stop_history_key'] = tui_supervisor._history_key([q1, ANSWER])
        saved_state['timed_out_input'] = tui_supervisor._save_visible_history(folder, None, [q2], [q2], None)
        saved_state['history_prompt_key'] = True
        atomic_json(state_path, saved_state)

        rej_same = self._send([q1, ANSWER, q2], messages=True, tools=True, client_cwd='/workspace', rejected=True)
        self.assertEqual(rej_same.get('code'), 'agy_tui_session_uncertain', rej_same)
        self.assertTrue(rej_same.get('tui_text_timeout_replay'), rej_same)

        diag_recovered = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace')
        self.assertNotEqual(diag_recovered.get('checkpoint_resume'), 'rollback', diag_recovered)
        self.assertIsNotNone(self.actors[-1].seed, 'timed_out_input 须走既有超时历史冷恢复而非回滚')
        self.assertTrue(any('第二轮推进' in str(item) for item in self.actors[-1].seed), self.actors[-1].seed)

    def test_rollback_deferred_until_prechecks_and_slot_pass(self):
        """P1-3：首次回滚须延后至 PDF 预处理、工位等待与凭据代次核验全部通过后再提交，任一写前失败不得破坏原盘。@return 无。"""
        from agy_runtime import pdf_render

        q1 = {'role': 'user', 'parts': [{'text': '基线第一轮'}]}
        q2 = {'role': 'user', 'parts': [{'text': '已写入第二轮'}]}
        q3 = {'role': 'user', 'parts': [{'text': '第三轮改问'}]}
        scope = self._scope_hash()
        folder = self.owner.sessions / scope

        self._send([q1], messages=True, tools=True, client_cwd='/workspace')
        actor1 = self.actors[-1]
        conv_id = actor1.resume
        t1, c1, f1, chunks = self._populate_transcripts_and_chunks(actor1, 'line-1')
        self._send([q1, ANSWER, q2], messages=True, tools=True, client_cwd='/workspace')
        self._populate_transcripts_and_chunks(actor1, 'line-2')
        t2_size = t1.stat().st_size
        state_before = (folder / 'session.json').read_bytes()

        # 1) 携带触发渲染失败的 PDF 命中回滚：返回写前拒绝，但 DB、转录、chunks、session.json 与 rollback/ 全部原封不动。
        bad_pdf_q3 = {
            'role': 'user',
            'parts': [
                {'text': '带坏PDF的改问'},
                {'inlineData': {'mimeType': 'application/pdf', 'data': base64.b64encode(b'%PDF-bad').decode('ascii')}},
            ],
        }
        with patch.object(pdf_render, 'expand_current_media', side_effect=InputError('invalid_gemini_media')):
            rej_pdf = self._send([q1, ANSWER, bad_pdf_q3], messages=True, tools=True, client_cwd='/workspace', rejected=True)
        self.assertEqual(rej_pdf.get('code'), 'invalid_gemini_media', rej_pdf)
        self.assertTrue(rej_pdf.get('before_send'), rej_pdf)
        with closing(sqlite3.connect(actor1.db)) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT idx FROM steps ORDER BY idx').fetchall()], [0, 1, 2])
        self.assertEqual(t1.stat().st_size, t2_size)
        self.assertTrue(chunks.exists())
        self.assertEqual((folder / 'session.json').read_bytes(), state_before)
        self.assertTrue((folder / 'rollback' / 'restore.json').is_file())

        # 2) 排队期间凭据换代（stale_credential_generation）：同样不得破坏原盘。
        orig_wait = self.owner._wait_for_worker_slot

        def bump_generation(*args, **kwargs):
            self.owner.credential_generation += 1
            return orig_wait(*args, **kwargs)

        with patch.object(self.owner, '_wait_for_worker_slot', side_effect=bump_generation):
            rej_stale = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace', rejected=True)
        self.assertEqual(rej_stale.get('code'), 'stale_credential_generation', rej_stale)
        with closing(sqlite3.connect(actor1.db)) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT idx FROM steps ORDER BY idx').fetchall()], [0, 1, 2])
        self.assertEqual(t1.stat().st_size, t2_size)
        self.assertTrue(chunks.exists())
        self.assertEqual((folder / 'session.json').read_bytes(), state_before)
        self.assertTrue((folder / 'rollback' / 'restore.json').is_file())

        # 2b) ImagePool.acquire() 失败及加载期间取消：原库、转录、chunks 与 session.json 均保持原状。
        orig_acquire = self.owner.pool.acquire.side_effect
        self.owner.pool.acquire.side_effect = OSError('image-acquire-failed')
        try:
            raw_img_err = self._submission([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace')
            raw_img_err['credential_snapshot']['credential_generation'] = self.owner.credential_generation
            self.owner.submit(raw_img_err)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == raw_img_err['request_id'] and kind in ('job_finalized', 'rejected'):
                    self.assertEqual(kind, 'job_finalized', data)
                    self.assertEqual(data.get('status'), 'error', data)
                    break
        finally:
            self.owner.pool.acquire.side_effect = orig_acquire
        with closing(sqlite3.connect(actor1.db)) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT idx FROM steps ORDER BY idx').fetchall()], [0, 1, 2])
        self.assertEqual(t1.stat().st_size, t2_size)
        self.assertTrue(chunks.exists())
        self.assertEqual((folder / 'session.json').read_bytes(), state_before)
        self.assertTrue((folder / 'rollback' / 'restore.json').is_file())

        raw_img_cancel = self._submission([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace')
        raw_img_cancel['credential_snapshot']['credential_generation'] = self.owner.credential_generation

        def cancel_during_acquire():
            self.owner.cancel(raw_img_cancel['request_id'], 3, first_output_timeout=True)
            return orig_acquire()

        self.owner.pool.acquire.side_effect = cancel_during_acquire
        try:
            self.owner.submit(raw_img_cancel)
            while True:
                kind, req, data = self.events.get(timeout=5)
                if req == raw_img_cancel['request_id'] and kind in ('job_finalized', 'rejected'):
                    self.assertEqual(kind, 'rejected', data)
                    self.assertTrue(data.get('before_send'), data)
                    self.assertEqual(data.get('code'), 'request_cancelled', data)
                    break
        finally:
            self.owner.pool.acquire.side_effect = orig_acquire
        with closing(sqlite3.connect(actor1.db)) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT idx FROM steps ORDER BY idx').fetchall()], [0, 1, 2])
        self.assertEqual(t1.stat().st_size, t2_size)
        self.assertTrue(chunks.exists())
        self.assertEqual((folder / 'session.json').read_bytes(), state_before)
        self.assertTrue((folder / 'rollback' / 'restore.json').is_file())

        # 3) 用新代次正常提交：此时才真正应用回滚并复用原会话。
        raw_ok = self._submission([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace')
        raw_ok['credential_snapshot']['credential_generation'] = self.owner.credential_generation
        self.owner.submit(raw_ok)
        while True:
            kind, req, data = self.events.get(timeout=5)
            if req == raw_ok['request_id'] and kind in ('job_finalized', 'rejected'):
                self.assertEqual(kind, 'job_finalized', data)
                self.assertEqual(data.get('status'), 'completed', data)
                self.assertEqual(data.get('tui_diagnostic', {}).get('checkpoint_resume'), 'rollback', data)
                break
        self.assertEqual(self.actors[-1].resume, conv_id)

    def test_rollback_survives_shadow_fork_and_staged_crash_recovery(self):
        """验证 away_summary 影子克隆不破坏 rollback/、换库前失败撤回哨兵、换库后崩溃保留 applying.json 并阻断影子、下轮幂等补完恢复。@return 无。"""
        q1 = {'role': 'user', 'parts': [{'text': '一轮'}]}
        q2 = {'role': 'user', 'parts': [{'text': '二轮'}]}
        q3 = {'role': 'user', 'parts': [{'text': '三轮'}]}
        scope = self._scope_hash()
        folder = self.owner.sessions / scope

        self._send([q1], messages=True, tools=True, client_cwd='/workspace')
        actor1 = self.actors[-1]
        conv_id = actor1.resume
        t1, c1, f1, chunks = self._populate_transcripts_and_chunks(actor1, 'line-1')
        t1_size = t1.stat().st_size

        self._send([q1, ANSWER, q2], messages=True, tools=True, client_cwd='/workspace')
        self._populate_transcripts_and_chunks(actor1, 'line-2')
        restore_manifest = json.loads((folder / 'rollback' / 'restore.json').read_text())

        shadow_info = {
            'folder': folder, 'source_root': folder, 'source_db': actor1.db,
            'session': conv_id, 'step': 2,
        }
        actor1.close()
        shadow_folder, reason = tui_supervisor._clone_shadow_checkpoint(shadow_info)
        self.assertIsNone(reason)
        self.assertEqual(shadow_folder, folder)
        tui_supervisor._recover_shadow_backup(folder)
        self.assertTrue((folder / 'rollback' / 'restore.json').is_file())

        with patch.object(tui_supervisor, '_replace_database', side_effect=OSError('pre-swap-io')):
            rej = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace', rejected=True)
        self.assertEqual(rej.get('code'), 'agy_tui_history_mismatch')
        self.assertTrue(rej.get('before_send'))
        self.assertFalse((folder / 'rollback' / 'applying.json').exists(), '换库前失败必须撤回 applying.json')
        self.assertEqual(json.loads((folder / 'session.json').read_text())['step'], 2)

        with patch.object(tui_supervisor.os, 'truncate', side_effect=OSError('post-swap-truncate-io')):
            rej2 = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace', rejected=True)
        self.assertEqual(rej2.get('code'), 'agy_tui_history_mismatch')
        self.assertTrue(rej2.get('before_send'))
        self.assertTrue((folder / 'rollback' / 'applying.json').is_file(), '换库后失败必须保留 applying.json 供补偿')
        self.assertFalse((folder / 'rollback' / 'backup.db').exists(), 'backup.db 已移入主库')

        shadow_val = {'model': 'gemini-3-flash', 'messages_history': True, 'tool_definitions': []}
        with self.owner.condition:
            self.assertIsNone(self.owner._select_shadow_fork(
                scope, shadow_val, [q1, ANSWER], 'away_summary', tui_supervisor._history_key([q1, ANSWER, q3]),
            ))

        diag = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace')
        self.assertEqual(diag.get('checkpoint_resume'), 'rollback', diag)
        self.assertFalse((folder / 'rollback' / 'applying.json').exists())
        self.assertEqual(t1.stat().st_size, t1_size)
        self.assertFalse(chunks.exists())
        self.assertEqual(self.actors[-1].resume, conv_id)
        self.assertEqual(restore_manifest['checkpoint']['session'], conv_id)

    def test_rollback_publish_invalidates_old_manifest_and_fails_open_on_corrupt_or_symlink(self):
        """验证滚动快照发布先失效旧清单防错配，以及缺库/损坏/符号链接越界时 fail-open 退回 agy_tui_history_mismatch。@return 无。"""
        q1 = {'role': 'user', 'parts': [{'text': '首问'}]}
        q2 = {'role': 'user', 'parts': [{'text': '次问'}]}
        q3 = {'role': 'user', 'parts': [{'text': '三问'}]}
        scope = self._scope_hash()
        folder = self.owner.sessions / scope

        self._send([q1], messages=True, tools=True, client_cwd='/workspace')
        self._send([q1, ANSWER, q2], messages=True, tools=True, client_cwd='/workspace')
        self.assertTrue((folder / 'rollback' / 'restore.json').is_file())

        state = json.loads((folder / 'session.json').read_text())
        with patch.object(tui_supervisor.sqlite3, 'connect', side_effect=sqlite3.OperationalError('busy')):
            ok = tui_supervisor._save_rollback_checkpoint(folder, state)
        self.assertFalse(ok)
        self.assertFalse((folder / 'rollback' / 'restore.json').exists())

        self.assertTrue(tui_supervisor._save_rollback_checkpoint(folder, state))
        orig_manifest = json.loads((folder / 'rollback' / 'restore.json').read_text())
        orig_manifest['checkpoint']['history_key'] = tui_supervisor._history_key([q1, ANSWER])
        atomic_json(folder / 'rollback' / 'restore.json', orig_manifest)

        (folder / 'rollback' / 'backup.db').unlink()
        rej_missing = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace', rejected=True)
        self.assertEqual(rej_missing.get('code'), 'agy_tui_history_mismatch')
        self.assertEqual(json.loads((folder / 'session.json').read_text())['step'], 2)

        outside = self.root / 'outside.db'
        outside.write_bytes(b'not-a-db')
        (folder / 'rollback' / 'backup.db').symlink_to(outside)
        rej_sym = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace', rejected=True)
        self.assertEqual(rej_sym.get('code'), 'agy_tui_history_mismatch')
        self.assertEqual(json.loads((folder / 'session.json').read_text())['step'], 2)

        # P1-4：损坏的普通 backup.db 文件必须在换库前被 SQLite 只读校验拦截，绝不覆写可用主库。
        (folder / 'rollback' / 'backup.db').unlink()
        (folder / 'rollback' / 'backup.db').write_bytes(b'corrupt-ordinary-file-not-sqlite')
        live_db = self.actors[-1].db
        rej_corrupt = self._send([q1, ANSWER, q3], messages=True, tools=True, client_cwd='/workspace', rejected=True)
        self.assertEqual(rej_corrupt.get('code'), 'agy_tui_history_mismatch')
        self.assertTrue(rej_corrupt.get('before_send'))
        self.assertFalse((folder / 'rollback' / 'applying.json').exists())
        self.assertEqual(json.loads((folder / 'session.json').read_text())['step'], 2)
        with closing(sqlite3.connect(live_db)) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT idx FROM steps ORDER BY idx').fetchall()], [0, 1, 2])


class SteerAndFallbackTests(TestCase):
    """覆盖超 10KB 工具输出 send-immediately steer 拆分、状态机、转录门禁与降级防线的真实行为单测。"""

    def setUp(self):
        """建立隔离临时目录。@return 无。"""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_plan_steer_exact_boundaries_json_escaping_and_mixed_batch(self):
        """核对 10,112B/10,113B 精确临界值、JSON 转义膨胀及多工具混合批次拆分契约。@return 无。"""
        from agy_runtime import tui_caller_tools

        exact = [{'id': 'c1', 'name': 'Read', 'response': {'content': 'a' * tui_caller_tools.MCP_OUTPUT_BUDGET}}]
        self.assertIsNone(tui_caller_tools.plan_steer(exact))

        over_by_one = [{'id': 'c1', 'name': 'Read',
                        'response': {'content': 'a' * (tui_caller_tools.MCP_OUTPUT_BUDGET + 1), 'is_error': True}}]
        plan = tui_caller_tools.plan_steer(over_by_one)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.steered_indices, frozenset({0}))
        self.assertEqual(plan.mcp_results[0]['response'],
                         {'content': tui_caller_tools.OUTPUT_FOLLOWS, 'is_error': True})
        self.assertTrue(plan.mcp_results[0]['_steered_placeholder'])
        self.assertIn('[From the result of Read (tool call c1):]', plan.steer_text)

        # 验证通过真实 CallerTools.deliver() 写出占位符时去掉 structuredContent 并保留 isError。
        normalized_tools = interactive.tool_definitions({'tools': [{'functionDeclarations': [TOOL]}]})
        caller = tui_caller_tools.CallerTools(self.root, normalized_tools)
        self.addCleanup(caller.close)
        call_file = caller.folder / 'call-001.json'
        call_file.write_text('{}', encoding='utf-8')
        caller.batch = {'calls': [{'id': 'c1', 'name': 'Read', 'args': {}}], 'bound': {0: call_file}, 'results': None}
        caller.accept(plan.mcp_results)
        caller.deliver()
        payload = json.loads((caller.folder / 'reply-001.json').read_bytes())
        self.assertEqual(payload['content'], [{'type': 'text', 'text': tui_caller_tools.OUTPUT_FOLLOWS}])
        self.assertTrue(payload['isError'])
        self.assertNotIn('structuredContent', payload)

        # 结构化 JSON 回包原文仅 7,000B，经 JSON 换行转义后超 10,500B，必须触发 steer。
        json_escaped = [{'id': 'c2', 'name': 'Bash', 'response': {'result': 'a\n' * 3500}}]
        json_plan = tui_caller_tools.plan_steer(json_escaped)
        self.assertIsNotNone(json_plan)
        self.assertEqual(json_plan.steered_indices, frozenset({0}))

        # 混合 2-call 批次（1 大 1 小）：大结果走占位符 + steer，小结果原样保留直走 MCP。
        mixed = [
            {'id': 'c-big', 'name': 'Read', 'response': {'content': 'X' * 15_000}},
            {'id': 'c-small', 'name': 'Read', 'response': {'content': 'SMALL_OK'}},
        ]
        mixed_plan = tui_caller_tools.plan_steer(mixed)
        self.assertIsNotNone(mixed_plan)
        self.assertEqual(mixed_plan.steered_indices, frozenset({0}))
        self.assertEqual(mixed_plan.mcp_results[0]['response'], {'content': tui_caller_tools.OUTPUT_FOLLOWS})
        self.assertEqual(mixed_plan.mcp_results[1], mixed[1])

        # 短输出 + 28KB tool_reminder + user_followup：短工具响应原样留在 MCP，提醒与插话有序进入 steer。
        reminder_only = [{
            'id': 'c-rem', 'name': 'Read', 'response': {'content': 'SHORT'},
            'system_reminder': '<system-reminder>\nCWD\n</system-reminder>',
            'tool_reminder': '<system-reminder>\n' + ('R' * 28_000) + '\n</system-reminder>',
            'user_followup': '请重点看报错',
        }]
        rem_plan = tui_caller_tools.plan_steer(reminder_only)
        self.assertIsNotNone(rem_plan)
        self.assertEqual(rem_plan.replaced_texts, ())
        self.assertEqual(rem_plan.mcp_results[0]['response'], {'content': 'SHORT'})
        self.assertNotIn('system_reminder', rem_plan.mcp_results[0])
        self.assertNotIn('tool_reminder', rem_plan.mcp_results[0])
        self.assertNotIn('user_followup', rem_plan.mcp_results[0])
        self.assertLess(rem_plan.steer_text.index('CWD'), rem_plan.steer_text.index('RRRR'))
        self.assertLess(rem_plan.steer_text.index('RRRR'), rem_plan.steer_text.index('请重点看报错'))

    def test_prepare_steer_chunks_splitting_sanitization_and_rejections(self):
        """核对超 180KB 切片、控制序列净化、超 8 片与纯控制字符体的写前拒绝。@return 无。"""
        from agy_runtime import tui_history

        # 220KB 带换行正文自动切成 2 片，并保留续片标记、\t 展开与 ANSI/\x1b[201~ 清理。
        lines = ['/cmd\t\x1b[31mred\x1b[0m\x1b[201~HEAD'] + [f'line-{i:05d}-' + ('x' * 90) for i in range(2200)]
        lines.append('TAIL_MARKER')
        chunks = interactive.prepare_steer_chunks('\n'.join(lines))
        self.assertIsNotNone(chunks)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[0].startswith('当前用户问题\n/cmd    redHEAD'))
        self.assertNotIn('\x1b', chunks[0])
        self.assertTrue(chunks[0].endswith(interactive.STEER_GOES_ON.strip()))
        self.assertTrue(chunks[1].startswith(interactive.STEER_CONTINUES_FROM))
        self.assertIn('TAIL_MARKER', chunks[1])
        for piece in chunks:
            framed = f'<USER_REQUEST>\n{piece}\n</USER_REQUEST>\n'.encode('utf-8')
            self.assertLessEqual(len(framed), tui_history.NATIVE_USER_BYTES)

        # 单行超 220KB 多字节中文（无换行）按 UTF-8 字符边界安全切分，不截断半个字符。
        cjk_chunks = interactive.prepare_steer_chunks('汉' * 75_000)
        self.assertIsNotNone(cjk_chunks)
        self.assertEqual(len(cjk_chunks), 2)
        self.assertEqual(cjk_chunks[0].count('汉') + cjk_chunks[1].count('汉'), 75_000)

        # 超过 STEER_MAX_CHUNKS（8 片 ≈ 1.4MB）返回 None 触发写前降级。
        self.assertIsNone(interactive.prepare_steer_chunks('A' * 1_600_000))

        # 被替换的原始工具输出非空白但经 native_text 后变空（纯控制序列），必须拒绝 steer。
        self.assertIsNone(interactive.prepare_steer_chunks('[From the result of Read:]\n\x1b[31m\x1b[0m',
                                                           replaced_texts=('\x1b[31m\x1b[0m',)))

    def test_plan_steer_per_item_isolation_priority_packing_and_order(self):
        """核对单笔隔离（超限/纯控制字符不连坐）、PDF 与提醒必保、小体积优先装填保序及换行二分收口。@return 无。"""
        from agy_runtime import tui_caller_tools, tui_history

        ok_a = 'ALPHA_' + ('A' * 50_000)
        ok_b = 'BRAVO_' + ('B' * 50_000)
        giant_2mb = 'G' * 2_000_000
        ansi_only = '\x1b[31m\x1b[0m' * 1500
        steer_img = {'type': 'image', 'mimeType': 'image/png', 'data': 'iVBORw0KGgo='}

        # 1. 混批（50KB + 2MB 巨型日志 + 50KB）：仅 2MB 隔离留在 MCP，两笔 50KB 照常按原始顺序进 steer。
        mixed_giant = [
            {'id': 'c0', 'name': 'Read', 'response': {'content': ok_a}},
            {'id': 'c1', 'name': 'Bash', 'response': {'content': giant_2mb}},
            {'id': 'c2', 'name': 'Read', 'response': {'content': ok_b}},
        ]
        plan = tui_caller_tools.plan_steer(mixed_giant)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.steered_indices, frozenset({0, 2}))
        self.assertEqual(plan.fallback_reason, 'budget_exceeded')
        self.assertTrue(plan.chunks)
        self.assertEqual(plan.mcp_results[0]['response'], {'content': tui_caller_tools.OUTPUT_FOLLOWS})
        self.assertEqual(plan.mcp_results[1], mixed_giant[1])
        self.assertEqual(plan.mcp_results[2]['response'], {'content': tui_caller_tools.OUTPUT_FOLLOWS})
        self.assertLess(plan.steer_text.index('ALPHA_'), plan.steer_text.index('BRAVO_'))
        self.assertNotIn('GGGGGG', plan.steer_text)

        # 2. 混批（纯 ANSI 控制字符 >10KB + 正常 50KB）：仅控制字符隔离留 MCP，正常大回包照常 steer。
        mixed_ansi = [
            {'id': 'c-ansi', 'name': 'Bash', 'response': {'content': ansi_only}},
            {'id': 'c-ok', 'name': 'Read', 'response': {'content': ok_a}},
        ]
        ansi_plan = tui_caller_tools.plan_steer(mixed_ansi)
        self.assertIsNotNone(ansi_plan)
        self.assertEqual(ansi_plan.steered_indices, frozenset({1}))
        self.assertEqual(ansi_plan.fallback_reason, 'unnormalizable')
        self.assertTrue(ansi_plan.chunks)
        self.assertEqual(ansi_plan.mcp_results[0], mixed_ansi[0])
        self.assertEqual(ansi_plan.mcp_results[1]['response'], {'content': tui_caller_tools.OUTPUT_FOLLOWS})

        # 3. PDF 附件 + 50KB 文件 + 2MB 巨型日志：PDF 强制层与 50KB 正常送达，2MB 留 MCP 不炸进程。
        pdf_mixed = [
            {
                'id': 'c-pdf', 'name': 'Read',
                'response': {'result': [{'type': 'document', 'source': {'type': 'attachment', 'images': [1, 2]}}]},
                '_steer_images': [steer_img, steer_img],
                '_steer_notes': ['[提示：PDF 2 页]'],
            },
            {'id': 'c-giant', 'name': 'Bash', 'response': {'content': giant_2mb}},
            {'id': 'c-ok', 'name': 'Read', 'response': {'content': ok_a}},
        ]
        pdf_plan = tui_caller_tools.plan_steer(pdf_mixed)
        self.assertIsNotNone(pdf_plan)
        self.assertEqual(len(pdf_plan.steer_images), 2)
        self.assertEqual(pdf_plan.steered_indices, frozenset({0, 2}))
        self.assertEqual(pdf_plan.fallback_reason, 'budget_exceeded')
        self.assertTrue(pdf_plan.chunks)
        self.assertEqual(pdf_plan.mcp_results[1], pdf_mixed[1])
        self.assertIn('第 1-2 张图片附件', pdf_plan.steer_text)
        self.assertIn('ALPHA_', pdf_plan.steer_text)

        # 4. 单笔 results[-1] 同时携带 2MB 日志 + 28KB tool_reminder + system_reminder + user_followup：
        #    必保元数据无损进入 steer（reminder_steered=True），仅 2MB 响应正文留回 MCP 且剥离已抽走元数据。
        giant_with_meta = [{
            'id': 'c-last', 'name': 'Bash',
            'response': {'content': giant_2mb},
            'system_reminder': '<system-reminder>\nCWD_HINT\n</system-reminder>',
            'tool_reminder': '<system-reminder>\n' + ('LONG_RULE_' * 3000) + '\n</system-reminder>',
            'user_followup': '请聚焦关键报错',
        }]
        meta_plan = tui_caller_tools.plan_steer(giant_with_meta)
        self.assertIsNotNone(meta_plan)
        self.assertTrue(meta_plan.chunks)
        self.assertTrue(meta_plan.reminder_steered)
        self.assertEqual(meta_plan.steered_indices, frozenset({0}))
        self.assertEqual(meta_plan.fallback_reason, 'budget_exceeded')
        self.assertEqual(meta_plan.mcp_results[0]['response'], {'content': giant_2mb})
        self.assertNotIn('system_reminder', meta_plan.mcp_results[0])
        self.assertNotIn('tool_reminder', meta_plan.mcp_results[0])
        self.assertNotIn('user_followup', meta_plan.mcp_results[0])
        self.assertIn('CWD_HINT', meta_plan.steer_text)
        self.assertIn('LONG_RULE_', meta_plan.steer_text)
        self.assertIn('请聚焦关键报错', meta_plan.steer_text)
        self.assertNotIn('GGGGGG', meta_plan.steer_text)

        # 5. 并发多笔单笔均合法但合计超 8 片（大小混排）：优先保小体积以最大化数量，同时正文严格保持原始调用顺序。
        overflow_batch = [
            {'id': 'c0', 'name': 'Read', 'response': {'content': 'M0_' + ('0' * 300_000)}},
            {'id': 'c1', 'name': 'Read', 'response': {'content': 'SMALL1_' + ('1' * 15_000)}},
            {'id': 'c2', 'name': 'Read', 'response': {'content': 'M2_' + ('2' * 300_000)}},
            {'id': 'c3', 'name': 'Read', 'response': {'content': 'SMALL3_' + ('3' * 20_000)}},
            {'id': 'c4', 'name': 'Read', 'response': {'content': 'M4_' + ('4' * 300_000)}},
            {'id': 'c5', 'name': 'Read', 'response': {'content': 'M5_' + ('5' * 300_000)}},
            {'id': 'c6', 'name': 'Read', 'response': {'content': 'M6_' + ('6' * 300_000)}},
            {'id': 'c7', 'name': 'Read', 'response': {'content': 'M7_' + ('7' * 300_000)}},
        ]
        overflow_plan = tui_caller_tools.plan_steer(overflow_batch)
        self.assertIsNotNone(overflow_plan)
        self.assertEqual(overflow_plan.fallback_reason, 'budget_exceeded')
        self.assertLessEqual(len(overflow_plan.chunks), interactive.STEER_MAX_CHUNKS)
        # 两笔小文件必须优先入选，且同体积 300KB 按原始下标前 4 笔入选（共 6 笔），最后 2 笔 300KB 溢流留 MCP。
        self.assertEqual(overflow_plan.steered_indices, frozenset({0, 1, 2, 3, 4, 5}))
        self.assertEqual(overflow_plan.mcp_results[6], overflow_batch[6])
        self.assertEqual(overflow_plan.mcp_results[7], overflow_batch[7])
        # 验证输出严格保持原始调用顺序 c0 < c1 < c2 < c3 < c4 < c5。
        positions = [overflow_plan.steer_text.index(tag) for tag in ('M0_', 'SMALL1_', 'M2_', 'SMALL3_', 'M4_', 'M5_')]
        self.assertEqual(positions, sorted(positions))
        for piece in overflow_plan.chunks:
            self.assertLessEqual(len(f'<USER_REQUEST>\n{piece}\n</USER_REQUEST>\n'.encode('utf-8')),
                                 tui_history.NATIVE_USER_BYTES)

        # 6. 换行边界回退二分收口：12 笔每笔 115KB 长行，总字节 1.38MB < 1.44MB 但因单行过长每片仅能落 1 行，
        #    必须通过二分回退找到真实可切分进 8 片的最大前缀，而非整批拒收。
        long_line_batch = [
            {'id': f'll-{i}', 'name': 'Read', 'response': {'content': f'LL{i:02d}_' + ('L' * 115_000)}}
            for i in range(12)
        ]
        ll_plan = tui_caller_tools.plan_steer(long_line_batch)
        self.assertIsNotNone(ll_plan)
        self.assertEqual(ll_plan.fallback_reason, 'budget_exceeded')
        self.assertTrue(ll_plan.chunks)
        self.assertLessEqual(len(ll_plan.chunks), interactive.STEER_MAX_CHUNKS)
        self.assertGreaterEqual(len(ll_plan.steered_indices), 7)
        self.assertLess(len(ll_plan.steered_indices), 12)
        for piece in ll_plan.chunks:
            self.assertLessEqual(len(f'<USER_REQUEST>\n{piece}\n</USER_REQUEST>\n'.encode('utf-8')),
                                 tui_history.NATIVE_USER_BYTES)

        # 6b. 混合长行非连续补位（P1 回归）：A(4行×100KB=4片)、B(5行×100KB=5片)、C(单行520KB=3片)，
        #     A+B 因换行回退需 9 片装不下，必须跳过 B 继续补位 C，最终入选 {0, 2} 且仅需 ≤8 片。
        non_contig_batch = [
            {'id': 'nc-a', 'name': 'Read', 'response': {'content': '\n'.join(f'A{i}_' + ('a' * 100_000) for i in range(4))}},
            {'id': 'nc-b', 'name': 'Read', 'response': {'content': '\n'.join(f'B{i}_' + ('b' * 100_000) for i in range(5))}},
            {'id': 'nc-c', 'name': 'Read', 'response': {'content': 'C_SINGLE_' + ('c' * 520_000)}},
        ]
        nc_plan = tui_caller_tools.plan_steer(non_contig_batch)
        self.assertIsNotNone(nc_plan)
        self.assertEqual(nc_plan.steered_indices, frozenset({0, 2}))
        self.assertEqual(nc_plan.fallback_reason, 'budget_exceeded')
        self.assertLessEqual(len(nc_plan.chunks), interactive.STEER_MAX_CHUNKS)
        self.assertEqual(nc_plan.mcp_results[1], non_contig_batch[1])
        self.assertLess(nc_plan.steer_text.index('A0_'), nc_plan.steer_text.index('C_SINGLE_'))
        self.assertNotIn('B0_', nc_plan.steer_text)

        # 7. 全批均超限 / 全批均不可规范化：chunks 为空、steered_indices 为空、MCP 保留原结果并给精确原因。
        all_giant = [{'id': 'g0', 'name': 'Bash', 'response': {'content': giant_2mb}}]
        all_giant_plan = tui_caller_tools.plan_steer(all_giant)
        self.assertIsNotNone(all_giant_plan)
        self.assertEqual(all_giant_plan.chunks, ())
        self.assertEqual(all_giant_plan.steered_indices, frozenset())
        self.assertEqual(all_giant_plan.mcp_results, all_giant)
        self.assertEqual(all_giant_plan.fallback_reason, 'budget_exceeded')

        all_ansi = [{'id': 'a0', 'name': 'Bash', 'response': {'content': ansi_only}}]
        all_ansi_plan = tui_caller_tools.plan_steer(all_ansi)
        self.assertIsNotNone(all_ansi_plan)
        self.assertEqual(all_ansi_plan.chunks, ())
        self.assertEqual(all_ansi_plan.steered_indices, frozenset())
        self.assertEqual(all_ansi_plan.mcp_results, all_ansi)
        self.assertEqual(all_ansi_plan.fallback_reason, 'unnormalizable')

        # 8. 极端 tool_reminder 自身超 1.44MB 留回 MCP、同批另一笔 50KB 走 steer 时，reminder_steered 必须为 False。
        giant_rem_batch = [
            {'id': 'c0', 'name': 'Read', 'response': {'content': ok_a}},
            {'id': 'c1', 'name': 'Read', 'response': {'content': 'SHORT'}, 'tool_reminder': 'R' * 1_600_000},
        ]
        giant_rem_plan = tui_caller_tools.plan_steer(giant_rem_batch)
        self.assertIsNotNone(giant_rem_plan)
        self.assertTrue(giant_rem_plan.chunks)
        self.assertEqual(giant_rem_plan.steered_indices, frozenset({0}))
        self.assertFalse(giant_rem_plan.reminder_steered)
        self.assertEqual(giant_rem_plan.mcp_results[1], giant_rem_batch[1])

    def test_deliver_isolated_fallback_diagnostics_and_serial_prewrite_recovery(self):
        """端到端核对 _deliver 的部分隔离诊断、PDF+巨型日志保活、全超限直走 MCP 及串行被隔离前置项的写前恢复。@return 无。"""
        from agy_runtime import tui_caller_tools, tui_history

        ok_text = 'OK_PAYLOAD_' + ('X' * 20_000)
        giant_2mb = 'G' * 2_000_000
        steer_img = {'type': 'image', 'mimeType': 'image/png', 'data': 'iVBORw0KGgo='}
        normalized_tools = interactive.tool_definitions({'tools': [{'functionDeclarations': [TOOL]}]})

        class FakeTerm:
            def __init__(self, *, busy=True, on_advance=None):
                self.pending = bytearray()
                self.prompt_submit_at = None
                self.prompt_submit_cap = None
                self.awaiting_paste_echo = False
                self.before_prompt_write = None
                self.has_error_card = False
                self._queued = 0
                self._on_advance = on_advance
                self.sent_pieces = []
                self.projection = SimpleNamespace(busy=lambda: busy, queued_count=lambda: self._queued)

            def redraw(self):
                pass

            def send(self, piece, *, before_write=None, diagnostic=None):
                self.sent_pieces.append(piece)
                self.before_prompt_write = before_write
                self.pending.extend(piece.encode('utf-8'))
                self.prompt_submit_at = time.monotonic()

            def advance(self, until, cancelled):
                if self._on_advance:
                    self._on_advance(self)
                if self.before_prompt_write is not None:
                    cb, self.before_prompt_write = self.before_prompt_write, None
                    cb()
                    self.pending.clear()
                    self.prompt_submit_at = None
                    self._queued += 1
                    return False
                return False

        def touch_sent_for(caller):
            def _hook(_term):
                for rf in sorted(caller.folder.glob('reply-*')):
                    sf = caller.folder / ('sent-' + rf.name[6:])
                    if not sf.exists():
                        sf.write_text('', encoding='utf-8')
            return _hook

        def make_actor(calls, *, busy=True, initial_bound=(), extra_advance=None):
            caller = tui_caller_tools.CallerTools(self.root, normalized_tools)
            self.addCleanup(caller.close)
            bound = {}
            for idx in initial_bound:
                cf = caller.folder / f'call-{idx:03d}.json'
                cf.write_text('{}', encoding='utf-8')
                bound[idx] = cf
            caller.batch = {'calls': calls, 'bound': bound, 'results': None}
            caller.native_turn_expired = lambda *a, **kw: False

            def combined_advance(term):
                if extra_advance:
                    extra_advance(term, caller)
                touch_sent_for(caller)(term)

            term = FakeTerm(busy=busy, on_advance=combined_advance)
            actor = object.__new__(interactive.Conversation)
            actor.home = self.root
            actor.work = self.root
            actor.resume = str(uuid4())
            actor.after_planner = 1
            actor.page_reader = None
            actor.planned_calls = None
            actor.caller = caller
            actor.terminal = term
            actor.steered_prompts = []
            actor.steered_image_counts = []
            actor.attachment_bar_dirty = False
            actor.last_delivery_steered = False
            actor.last_delivery_reminder_steered = False
            return actor, caller, term

        calls_2 = [{'id': 'c0', 'name': 'Read', 'args': {}}, {'id': 'c1', 'name': 'Read', 'args': {}}]

        # A. 混批（20KB + 2MB）：20KB 经 steer 送达占位，2MB 原始文本走 MCP，诊断同时记录 steered 与 budget_exceeded。
        actor_a, caller_a, term_a = make_actor(calls_2, initial_bound=(0, 1))
        diag_a = SimpleNamespace(facts={})
        actor_a._deliver(
            [{'id': 'c0', 'name': 'Read', 'response': {'content': ok_text}},
             {'id': 'c1', 'name': 'Read', 'response': {'content': giant_2mb}}],
            time.monotonic() + 5, Event(), lambda: None, diagnostic=diag_a,
        )
        self.assertTrue(actor_a.last_delivery_steered)
        self.assertEqual(diag_a.facts, {
            'tool_output_steered': True,
            'tool_steer_chunks': 1,
            'tool_steer_fallback': 'budget_exceeded',
        })
        self.assertEqual(json.loads((caller_a.folder / 'reply-000.json').read_bytes())['content'][0]['text'],
                         tui_caller_tools.OUTPUT_FOLLOWS)
        self.assertEqual(json.loads((caller_a.folder / 'reply-001.json').read_bytes())['content'][0]['text'],
                         giant_2mb)
        self.assertEqual(len(term_a.sent_pieces), 1)

        # B. PDF 附件 + 2MB 混批：照常忙态挂图送达，绝不抛 native_tool_steer_failed。
        actor_b, caller_b, _ = make_actor(calls_2, initial_bound=(0, 1))
        diag_b = SimpleNamespace(facts={})
        attached = []
        with patch.object(tui_history, 'attach_images',
                          side_effect=lambda imgs, *a, **kw: attached.append(len(imgs))):
            actor_b._deliver(
                [{'id': 'c0', 'name': 'Read',
                  'response': {'result': [{'type': 'document', 'source': {'type': 'attachment', 'images': [1]}}]},
                  '_steer_images': [steer_img]},
                 {'id': 'c1', 'name': 'Read', 'response': {'content': giant_2mb}}],
                time.monotonic() + 5, Event(), lambda: None, diagnostic=diag_b,
            )
        self.assertEqual(attached, [1])
        self.assertTrue(actor_b.last_delivery_steered)
        self.assertEqual(diag_b.facts.get('tool_steer_images'), 1)
        self.assertEqual(diag_b.facts.get('tool_steer_fallback'), 'budget_exceeded')
        self.assertEqual(json.loads((caller_b.folder / 'reply-001.json').read_bytes())['content'][0]['text'],
                         giant_2mb)

        # C. 全批 2MB：不走 PTY steer，直接发往 MCP 并记 budget_exceeded。
        actor_c, caller_c, term_c = make_actor([calls_2[0]], initial_bound=(0,))
        diag_c = SimpleNamespace(facts={})
        actor_c._deliver(
            [{'id': 'c0', 'name': 'Read', 'response': {'content': giant_2mb}}],
            time.monotonic() + 5, Event(), lambda: None, diagnostic=diag_c,
        )
        self.assertFalse(actor_c.last_delivery_steered)
        self.assertEqual(term_c.sent_pieces, [])
        self.assertEqual(diag_c.facts, {'tool_steer_fallback': 'budget_exceeded'})
        self.assertEqual(json.loads((caller_c.folder / 'reply-000.json').read_bytes())['content'][0]['text'],
                         giant_2mb)

        # D. 串行 2-call 批次：Call 0 为被隔离的 2MB（未修改，不在 steered_indices），Call 1 为 20KB；
        #    阶段一放行 Call 0 解锁 Call 1 后，阶段二遇 ready_timeout 仍可安全写前降级恢复 Call 1，绝不误杀进程。
        def unlock_second(_term, caller):
            if (caller.folder / 'reply-000.json').is_file() and 1 not in caller.batch['bound']:
                cf = caller.folder / 'call-001.json'
                cf.write_text('{}', encoding='utf-8')
                caller.batch['bound'][1] = cf

        actor_d, caller_d, _ = make_actor(calls_2, busy=False, initial_bound=(0,), extra_advance=unlock_second)
        caller_d._bind = lambda: None
        diag_d = SimpleNamespace(facts={})
        delivered_d = []
        with patch.object(interactive, 'STEER_READY_SECONDS', 0.01), \
                patch.object(interactive, 'STEER_READY_REDRAW_SECONDS', 0.005):
            actor_d._deliver(
                [{'id': 'c0', 'name': 'Read', 'response': {'content': giant_2mb}},
                 {'id': 'c1', 'name': 'Read', 'response': {'content': ok_text}}],
                time.monotonic() + 5, Event(), lambda: delivered_d.append(True), diagnostic=diag_d,
            )
        self.assertEqual(delivered_d, [True])
        self.assertFalse(actor_d.last_delivery_steered)
        self.assertEqual(diag_d.facts, {'tool_steer_fallback': 'ready_timeout'})
        self.assertEqual(json.loads((caller_d.folder / 'reply-000.json').read_bytes())['content'][0]['text'],
                         giant_2mb)
        self.assertEqual(json.loads((caller_d.folder / 'reply-001.json').read_bytes())['content'][0]['text'],
                         ok_text)

        # E. 真实 _deliver 链路核对 on_delivered 回调读取的 last_delivery_reminder_steered：
        #    1) 长规则入选 steer -> True；2) 极端 2MB 长规则隔离留 MCP 而另笔进 steer -> False；3) 写前降级 -> False。
        long_rem = '<system-reminder>\n' + ('REM_BODY_' * 3000) + '\n</system-reminder>'
        observed_e1 = []
        actor_e1, _, _ = make_actor(calls_2, initial_bound=(0, 1))
        actor_e1._deliver(
            [{'id': 'c0', 'name': 'Read', 'response': {'content': ok_text}},
             {'id': 'c1', 'name': 'Read', 'response': {'content': giant_2mb}, 'tool_reminder': long_rem}],
            time.monotonic() + 5, Event(),
            lambda: observed_e1.append((actor_e1.last_delivery_steered, actor_e1.last_delivery_reminder_steered)),
        )
        self.assertEqual(observed_e1, [(True, True)])

        observed_e2 = []
        actor_e2, _, _ = make_actor(calls_2, initial_bound=(0, 1))
        actor_e2._deliver(
            [{'id': 'c0', 'name': 'Read', 'response': {'content': ok_text}},
             {'id': 'c1', 'name': 'Read', 'response': {'content': 'SHORT'}, 'tool_reminder': 'R' * 1_600_000}],
            time.monotonic() + 5, Event(),
            lambda: observed_e2.append((actor_e2.last_delivery_steered, actor_e2.last_delivery_reminder_steered)),
        )
        self.assertEqual(observed_e2, [(True, False)])

        observed_e3 = []
        actor_e3, _, _ = make_actor([calls_2[0]], busy=False, initial_bound=(0,))
        with patch.object(interactive, 'STEER_READY_SECONDS', 0.01), \
                patch.object(interactive, 'STEER_READY_REDRAW_SECONDS', 0.005):
            actor_e3._deliver(
                [{'id': 'c0', 'name': 'Read', 'response': {'content': 'SHORT'}, 'tool_reminder': long_rem}],
                time.monotonic() + 5, Event(),
                lambda: observed_e3.append((actor_e3.last_delivery_steered, actor_e3.last_delivery_reminder_steered)),
            )
        self.assertEqual(observed_e3, [(False, False)])

    def test_queued_count_parsing_and_echo_isolation(self):
        """核对 queued_count 仅统计输入框双横线上方紧邻 Sending to agent... 的排队行，忽略回显伪匹配。@return 无。"""
        def render(lines):
            proj = object.__new__(interactive.TextProjection)
            proj.screen = SimpleNamespace(display=lines)
            return proj.queued_count()

        border = '─' * 60
        self.assertEqual(render(['Working...', border, '>', border, 'esc to cancel']), 0)
        # 工具回显里含字面 Sending to agent... 且上方不在输入框紧邻位，必须返回 0。
        self.assertEqual(render([
            '  export const S = "Sending to agent..."',
            '  ⎿  Sending to agent...',
            '⣷  Working...',
            border, '>', border, 'esc to cancel',
        ]), 0)
        self.assertEqual(render([
            'Working...',
            '▸ CHUNK1...',
            '  ⎿  Sending to agent...',
            border, '>', border, '  Press up to edit queued messages',
        ]), 1)
        self.assertEqual(render([
            'Working...',
            '▸ CHUNK1...',
            '▸ CHUNK2...',
            '▸ CHUNK3...',
            '  ⎿  Sending to agent...',
            border, '>', border, '  Press up to edit queued messages',
        ]), 3)

    def test_answer_steer_whitelist_unconsumed_and_live_projection_gate(self):
        """核对 _answer 仅放行有序白名单 steer、未消费时 fail-closed，以及 _wait 在未确认前禁止提前投影。@return 无。"""
        home = self.root / 'home'
        session = str(uuid4())
        transcript = home / '.gemini/antigravity-cli/brain' / session / '.system_generated/logs/transcript_full.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        model = 'gemini-3.1-pro-low'

        def write_rows(rows):
            transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

        base = [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\n读大文件\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '', 'tool_calls': [{'name': 'mcp_flowercaller_Read', 'args': {'file_path': '/a'}}]},
            {'step_index': 2, 'type': 'GENERIC', 'source': 'MODEL', 'status': 'DONE', 'content': 'placeholder'},
        ]

        # 1. 合法两片 steer + 终态模型步：完整通过并标记 steers_confirmed=True。
        write_rows([
            *base,
            {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n'},
            {'step_index': 4, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nchunk-2\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n'},
            {'step_index': 5, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '已读完两片'},
        ])
        owner, answer, _, _, progress = interactive._answer(
            home, session, -1, '读大文件', model, after_planner=1, steered_prompts=('chunk-1', 'chunk-2'),
        )
        self.assertEqual(owner, session)
        self.assertEqual(answer['text'], '已读完两片')
        self.assertTrue(progress.steers_confirmed)
        self.assertEqual(progress.last_steer_step, 4)

        # 2. 尚未写出 steer 时 steers_confirmed=False；且未消费即出现 DONE 模型步直接抛 native_tool_steer_unconsumed。
        write_rows(base)
        _, pending_answer, _, _, pending_progress = interactive._answer(
            home, session, -1, '读大文件', model, after_planner=1, steered_prompts=('chunk-1',),
        )
        self.assertIsNone(pending_answer)
        self.assertFalse(pending_progress.steers_confirmed)

        write_rows([
            *base,
            {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '漏消费直接回复'},
        ])
        with self.assertRaises(InputError) as ctx:
            interactive._answer(home, session, -1, '读大文件', model, after_planner=1, steered_prompts=('chunk-1',))
        self.assertEqual(str(ctx.exception), 'agy_tui_native_tool_mismatch')
        self.assertEqual(ctx.exception.diagnostic_code, 'native_tool_steer_unconsumed')

        # 3. 合法 steer USER_INPUT 处于 PENDING/RUNNING 进行中态时保持未确认等待下一拍落盘 DONE（消除时间差误杀），
        #    但若未切 DONE 就出现终态模型步仍严格拦为 native_tool_steer_unconsumed；
        #    伪造正文/非法来源/错误终态/预期外额外 USER_INPUT 仍严格抛 agy_tui_turn_ownership_changed 并带细分诊断子码。
        for inflight_status in ('PENDING', 'RUNNING'):
            write_rows([
                *base,
                {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': inflight_status,
                 'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
            ])
            _, inflight_answer, inflight_proj, _, inflight_progress = interactive._answer(
                home, session, -1, '读大文件', model, after_planner=1, steered_prompts=('chunk-1',),
            )
            self.assertIsNone(inflight_answer)
            self.assertFalse(inflight_proj)
            self.assertFalse(inflight_progress.steers_confirmed)

            write_rows([
                *base,
                {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': inflight_status,
                 'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
                {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
                 'content': '未落盘 DONE 即抢跑回复'},
            ])
            with self.assertRaises(InputError) as ctx:
                interactive._answer(home, session, -1, '读大文件', model, after_planner=1, steered_prompts=('chunk-1',))
            self.assertEqual(str(ctx.exception), 'agy_tui_native_tool_mismatch')
            self.assertEqual(ctx.exception.diagnostic_code, 'native_tool_steer_unconsumed')

        # 追加式日志（同行先 RUNNING 后 DONE）应正常确认 steer 并交付答案。
        write_rows([
            *base,
            {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'RUNNING',
             'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
            {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
            {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '切换 DONE 后成功'},
        ])
        _, transitioned, _, _, transitioned_progress = interactive._answer(
            home, session, -1, '读大文件', model, after_planner=1, steered_prompts=('chunk-1',),
        )
        self.assertEqual(transitioned['text'], '切换 DONE 后成功')
        self.assertTrue(transitioned_progress.steers_confirmed)

        for bad_row, expected_steers, expected_code in (
            (
                {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                 'content': '<USER_REQUEST>\nwrong-body\n</USER_REQUEST>\n'},
                ('chunk-1',),
                'ownership_steer_content',
            ),
            (
                {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'ERROR',
                 'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
                ('chunk-1',),
                'ownership_steer_status',
            ),
            (
                {'step_index': 3, 'type': 'USER_INPUT', 'source': 'SYSTEM', 'status': 'DONE',
                 'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
                ('chunk-1',),
                'ownership_steer_source',
            ),
            (
                {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                 'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
                (),
                'ownership_unexpected_user_input',
            ),
        ):
            write_rows([*base, bad_row])
            with self.assertRaises(InputError) as ctx:
                interactive._answer(home, session, -1, '读大文件', model, after_planner=1, steered_prompts=expected_steers)
            self.assertEqual(str(ctx.exception), 'agy_tui_turn_ownership_changed')
            self.assertEqual(ctx.exception.diagnostic_code, expected_code)
            diag = interactive.AttemptDiagnostics()
            diag.failure(ctx.exception)
            self.assertEqual(diag.facts['error_code'], expected_code)

        # 4. _wait() 在 steers_confirmed=False 期间禁止 _live_planner 提前流式输出；确认后立即恢复正文与 tool_start 投影（P1-2）。
        write_rows(base)
        ticks = [0]
        projected_deltas = []
        projected_tools = []
        live_calls = []
        next_call = {'id': 'c-next', 'name': 'Read', 'args': {'path': 'x.py'}}

        class StubTerminal:
            pending = bytearray()
            prompt_submit_at = None
            has_error_card = False

            def advance(self, until, cancelled):
                ticks[0] += 1
                if ticks[0] == 2:
                    # 第 2 拍仅落盘 steer USER_INPUT（尚无终态 PLANNER_RESPONSE），解除投影门禁。
                    write_rows([
                        *base,
                        {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                         'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
                    ])
                elif ticks[0] == 3:
                    # 第 3 拍落盘带工具调用的终态 PLANNER_RESPONSE，核对已投影的预览正文与首个工具。
                    write_rows([
                        *base,
                        {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                         'content': '<USER_REQUEST>\nchunk-1\n</USER_REQUEST>\n'},
                        {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                         'model': model, 'content': '预览正文',
                         'tool_calls': [{'name': 'mcp_flowercaller_Read', 'args': {'path': 'x.py'}}]},
                    ])
                return False

        stub_caller = SimpleNamespace(
            live_call=lambda raw: next_call,
            observe=lambda h, ans, diagnostic=None: [next_call],
        )
        actor = object.__new__(interactive.Conversation)
        actor.home = home
        actor.resume = session
        actor.cursor = -1
        actor.prompt = '读大文件'
        actor.model = model
        actor.after_planner = 1
        actor.input_image_count = 0
        actor.caller = stub_caller
        actor.page_reader = None
        actor.worker_id = 'w1'
        actor.steered_prompts = ['chunk-1']
        actor.last_delivery_steered = True
        actor.terminal = StubTerminal()

        def fake_live(h, s, after):
            live_calls.append(after)
            return (4, '预览正文', b'raw-call')

        with patch.object(interactive, '_live_planner', side_effect=fake_live):
            final = actor._wait(
                time.monotonic() + 5, Event(), None,
                lambda o, w, d: projected_deltas.append(d),
                lambda o, w, c: projected_tools.append(c),
            )
        # 第 1 拍未确认 steer 时未调用 _live_planner；第 2 拍确认后以 last_steer_step=3 恢复投影正文与 tool_start。
        self.assertEqual(live_calls, [3])
        self.assertEqual(projected_deltas, ['预览正文'])
        self.assertEqual(projected_tools, [next_call])
        self.assertEqual(final['calls'], [next_call])
        self.assertEqual(final['text'], '')

    def test_deliver_two_phase_hold_last_fallback_and_irreversible_fail_closed(self):
        """核对两阶段交付的写前降级、串行不可逆批次 fail-closed 与写后超时转 pre-delivery tool_mismatch。@return 无。"""
        from agy_runtime import tui_caller_tools

        class FakeProjection:
            def __init__(self, busy_val=False, queued_val=0):
                self._busy = busy_val
                self._queued = queued_val

            def busy(self):
                return self._busy

            def queued_count(self):
                return self._queued

        class FakeTerminal:
            def __init__(self, proj, on_advance=None):
                self.projection = proj
                self.pending = bytearray()
                self.prompt_submit_at = None
                self.prompt_submit_cap = None
                self.awaiting_paste_echo = False
                self.before_prompt_write = None
                self.has_error_card = False
                self.redrew = 0
                self.on_advance = on_advance

            def redraw(self):
                self.redrew += 1

            def send(self, piece, *, before_write=None, diagnostic=None):
                self.before_prompt_write = before_write
                self.pending.extend(piece.encode('utf-8'))
                self.prompt_submit_at = time.monotonic()

            def advance(self, until, cancelled):
                if cancelled.is_set():
                    raise InputError('request_cancelled')
                if until is not None and time.monotonic() >= until:
                    raise InputError('request_deadline_exceeded')
                if self.on_advance:
                    self.on_advance(self)
                return False

        normalized_tools = interactive.tool_definitions({'tools': [{'functionDeclarations': [TOOL]}]})

        def make_actor(calls, terminal, *, initial_bound=()):
            caller = tui_caller_tools.CallerTools(self.root, normalized_tools)
            self.addCleanup(caller.close)
            bound = {}
            for idx in initial_bound:
                cf = caller.folder / f'call-{idx:03d}.json'
                cf.write_text('{}', encoding='utf-8')
                bound[idx] = cf
            caller.batch = {'calls': calls, 'bound': bound, 'results': None}
            caller.native_turn_expired = lambda *a, **kw: False
            actor = object.__new__(interactive.Conversation)
            actor.home = self.root
            actor.resume = str(uuid4())
            actor.after_planner = 1
            actor.page_reader = None
            actor.planned_calls = None
            actor.caller = caller
            actor.terminal = terminal
            actor.steered_prompts = []
            actor.last_delivery_steered = False
            return actor, caller

        big_text = 'B' * 15_000
        calls_2 = [{'id': 'c1', 'name': 'Read', 'args': {}}, {'id': 'c2', 'name': 'Read', 'args': {}}]

        # 1. 并行 2-call 批次：全批已绑齐且写前 ready_timeout，干净降级恢复原始回包。
        def touch_sent(term):
            for rf in caller_p.folder.glob('reply-*'):
                (caller_p.folder / ('sent-' + rf.name[6:])).write_text('', encoding='utf-8')

        proj_not_busy = FakeProjection(busy_val=False, queued_val=0)
        term_p = FakeTerminal(proj_not_busy, on_advance=touch_sent)
        actor_p, caller_p = make_actor(calls_2, term_p, initial_bound=(0, 1))
        delivered_flag = []
        diag = SimpleNamespace(facts={})
        with patch.object(interactive, 'STEER_READY_SECONDS', 0.01), \
                patch.object(interactive, 'STEER_READY_REDRAW_SECONDS', 0.005):
            actor_p._deliver(
                [{'id': 'c1', 'name': 'Read', 'response': {'content': big_text}},
                 {'id': 'c2', 'name': 'Read', 'response': {'content': 'OK'}}],
                time.monotonic() + 5, Event(), lambda: delivered_flag.append(True), diagnostic=diag,
            )
        self.assertEqual(delivered_flag, [True])
        self.assertFalse(actor_p.last_delivery_steered)
        self.assertEqual(diag.facts.get('tool_steer_fallback'), 'ready_timeout')
        reply0 = json.loads((caller_p.folder / 'reply-000.json').read_bytes())
        self.assertEqual(reply0['content'][0]['text'], big_text)

        # 2. 串行 2-call 批次：Call 0 为超大回包（已先放行占位符以解锁 Call 1，不可逆），随后 steer 超时必须 fail-closed
        #    并抛 pre-delivery agy_tui_native_tool_mismatch（native_tool_steer_timeout），绝不调用 on_delivered。
        bound_step = [0]

        def bind_second(self_caller):
            if 1 not in self_caller.batch['bound'] and bound_step[0] >= 1:
                cf = self_caller.folder / 'call-001.json'
                cf.write_text('{}', encoding='utf-8')
                self_caller.batch['bound'][1] = cf

        def advance_serial(term):
            if (caller_s.folder / 'reply-000.json').is_file():
                bound_step[0] += 1

        term_s = FakeTerminal(FakeProjection(busy_val=False, queued_val=0), on_advance=advance_serial)
        actor_s, caller_s = make_actor(calls_2, term_s, initial_bound=(0,))
        caller_s._bind = lambda: bind_second(caller_s)
        on_delivered_s = Mock()
        with patch.object(interactive, 'STEER_READY_SECONDS', 0.01), \
                patch.object(interactive, 'STEER_READY_REDRAW_SECONDS', 0.005):
            with self.assertRaises(InputError) as ctx:
                actor_s._deliver(
                    [{'id': 'c1', 'name': 'Read', 'response': {'content': big_text}},
                     {'id': 'c2', 'name': 'Read', 'response': {'content': 'OK'}}],
                    time.monotonic() + 5, Event(), on_delivered_s,
                )
        self.assertEqual(str(ctx.exception), 'agy_tui_native_tool_mismatch')
        self.assertEqual(ctx.exception.diagnostic_code, 'native_tool_steer_timeout')
        on_delivered_s.assert_not_called()
        # 末笔 Call 1 被 hold_last=True 牢牢暂扣，绝未写入 reply-001.json。
        self.assertFalse((caller_s.folder / 'reply-001.json').exists())

        # 3. 写后（wrote_pty=True）屏幕 ack 超时：哪怕单工具也不得降级，必须 fail-closed 抛 native_tool_steer_timeout。
        def write_then_stall(term):
            if term.before_prompt_write is not None:
                cb, term.before_prompt_write = term.before_prompt_write, None
                cb()
            term.pending.clear()
            term.prompt_submit_at = None

        term_ack = FakeTerminal(FakeProjection(busy_val=True, queued_val=0), on_advance=write_then_stall)
        actor_ack, caller_ack = make_actor([calls_2[0]], term_ack, initial_bound=(0,))
        on_delivered_ack = Mock()
        with patch.object(interactive, 'STEER_ACK_SECONDS', 0.02), \
                patch.object(interactive, 'STEER_REDRAW_AFTER_SECONDS', 0.01):
            with self.assertRaises(InputError) as ctx:
                actor_ack._deliver(
                    [{'id': 'c1', 'name': 'Read', 'response': {'content': big_text}}],
                    time.monotonic() + 5, Event(), on_delivered_ack,
                )
        self.assertEqual(str(ctx.exception), 'agy_tui_native_tool_mismatch')
        self.assertEqual(ctx.exception.diagnostic_code, 'native_tool_steer_timeout')
        self.assertGreaterEqual(term_ack.redrew, 1)
        on_delivered_ack.assert_not_called()

    def test_optional_hint_192kb_budget_guard_and_cwd_output_txt_rule(self):
        """核对 client_cwd_hint 包含容器 output.txt 禁读规则，且通用预算守卫在近 192KB 时静默省略提示。@return 无。"""
        from agy_runtime import tui_history

        cwd_hint = interactive.client_cwd_hint('/workspace/demo')
        self.assertIn('/native/agy-tui-sessions/', cwd_hint)
        self.assertIn('output.txt', cwd_hint)

        near_limit = 'x' * (tui_history.NATIVE_USER_BYTES - 120)
        prompt, injected = tui_supervisor._try_append_optional_hint(near_limit, interactive.LAZY_TOOL_HINT, 0)
        self.assertFalse(injected)
        self.assertEqual(prompt, near_limit)

        small, injected_small = tui_supervisor._try_append_optional_hint('你好', interactive.LAZY_TOOL_HINT, 0)
        self.assertTrue(injected_small)
        self.assertIn(interactive.LAZY_TOOL_HINT.strip(), small)

    def test_deliver_consecutive_success_and_pty_io_failure_mapping(self):
        """核对连续两批 steer 成功交付顺序/白名单累计，以及不可逆阶段进程退出与 PTY OSError 统一映射为 native_tool_steer_failed。@return 无。"""
        from agy_runtime import tui_caller_tools

        normalized_tools = interactive.tool_definitions({'tools': [{'functionDeclarations': [TOOL]}]})

        class DrivenProjection:
            def __init__(self, busy_val=True):
                self._busy = busy_val
                self._queued = 0

            def busy(self):
                return self._busy

            def queued_count(self):
                return self._queued

        class DrivenTerminal:
            def __init__(self, proj, on_advance=None, on_redraw=None):
                self.projection = proj
                self.pending = bytearray()
                self.prompt_submit_at = None
                self.prompt_submit_cap = None
                self.awaiting_paste_echo = False
                self.before_prompt_write = None
                self.has_error_card = False
                self.on_advance = on_advance
                self.on_redraw = on_redraw
                self.sent_pieces = []

            def redraw(self):
                if self.on_redraw:
                    self.on_redraw()

            def send(self, piece, *, before_write=None, diagnostic=None):
                self.sent_pieces.append(piece)
                self.before_prompt_write = before_write
                self.pending.extend(piece.encode('utf-8'))
                self.prompt_submit_at = time.monotonic()

            def advance(self, until, cancelled):
                if cancelled.is_set():
                    raise InputError('request_cancelled')
                if until is not None and time.monotonic() >= until:
                    raise InputError('request_deadline_exceeded')
                if self.on_advance:
                    self.on_advance(self)
                return False

        # 1. 连续两批成功 steer（批次 1 为 220KB 双分片 + 小结果并行批次；批次 2 为 15KB 单工具），
        #    核对全部 steer 排队确认前未放行任何 reply-*、全部 sent-* 到齐后唯一调用 on_delivered，以及累计白名单。
        proj = DrivenProjection(busy_val=True)
        caller = tui_caller_tools.CallerTools(self.root, normalized_tools)
        self.addCleanup(caller.close)
        reply_seen_before_ack = []

        delivered_count = [0]
        partial_sent_checked = []

        def drive_success(term):
            if term.before_prompt_write is not None:
                cb, term.before_prompt_write = term.before_prompt_write, None
                cb()
                # 每片写入时，所有 reply-* 必须仍处于暂扣状态（未落盘）。
                if list(caller.folder.glob('reply-*')):
                    reply_seen_before_ack.append(True)
                term.pending.clear()
                term.prompt_submit_at = None
                proj._queued += 1
                return
            # 每次推进仅确认一笔尚未到齐的 sent-*，验证双工具只到首笔 sent-* 时绝不提前触发 on_delivered。
            pending_replies = sorted(rf for rf in caller.folder.glob('reply-*')
                                     if not (caller.folder / ('sent-' + rf.name[6:])).exists())
            if pending_replies:
                if len(pending_replies) == 1 and len(list(caller.folder.glob('reply-*'))) == 2:
                    partial_sent_checked.append(delivered_count[0])
                rf = pending_replies[0]
                (caller.folder / ('sent-' + rf.name[6:])).write_text('', encoding='utf-8')

        term = DrivenTerminal(proj, on_advance=drive_success)
        actor = object.__new__(interactive.Conversation)
        actor.home = self.root
        actor.resume = str(uuid4())
        actor.after_planner = 1
        actor.page_reader = None
        actor.planned_calls = None
        actor.caller = caller
        actor.terminal = term
        actor.steered_prompts = []
        actor.last_delivery_steered = False
        caller.native_turn_expired = lambda *a, **kw: False

        # 批次 1：2-call（220KB 2-chunk + small）
        c0, c1 = caller.folder / 'call-b1a.json', caller.folder / 'call-b1b.json'
        c0.write_text('{}', encoding='utf-8')
        c1.write_text('{}', encoding='utf-8')
        caller.batch = {
            'calls': [{'id': 'b1a', 'name': 'Read', 'args': {}}, {'id': 'b1b', 'name': 'Read', 'args': {}}],
            'bound': {0: c0, 1: c1},
            'results': None,
        }
        huge_220k = ('H\n' + ('x' * 99 + '\n') * 2200 + 'T')
        diag1 = SimpleNamespace(facts={})
        actor._deliver(
            [{'id': 'b1a', 'name': 'Read', 'response': {'content': huge_220k}},
             {'id': 'b1b', 'name': 'Read', 'response': {'content': 'SMALL'}}],
            time.monotonic() + 5, Event(), lambda: delivered_count.__setitem__(0, delivered_count[0] + 1),
            diagnostic=diag1,
        )
        self.assertEqual(reply_seen_before_ack, [])
        self.assertEqual(partial_sent_checked, [0])
        self.assertEqual(delivered_count[0], 1)
        self.assertTrue(actor.last_delivery_steered)
        self.assertEqual(diag1.facts, {'tool_output_steered': True, 'tool_steer_chunks': 2})
        self.assertEqual(len(actor.steered_prompts), 2)
        self.assertEqual(json.loads((caller.folder / 'reply-b1a.json').read_bytes())['content'][0]['text'],
                         tui_caller_tools.OUTPUT_FOLLOWS)
        self.assertEqual(json.loads((caller.folder / 'reply-b1b.json').read_bytes())['content'][0]['text'], 'SMALL')

        # 批次 2：先模拟原厂消费完上一轮排队（queued 清零），再连续 steer 15KB 单工具。
        proj._queued = 0
        for old in list(caller.folder.glob('reply-*')) + list(caller.folder.glob('sent-*')):
            old.unlink()
        c2 = caller.folder / 'call-b2.json'
        c2.write_text('{}', encoding='utf-8')
        caller.batch = {'calls': [{'id': 'b2', 'name': 'Read', 'args': {}}], 'bound': {0: c2}, 'results': None}
        diag2 = SimpleNamespace(facts={})
        actor._deliver(
            [{'id': 'b2', 'name': 'Read', 'response': {'content': 'Y' * 15_000}}],
            time.monotonic() + 5, Event(), lambda: delivered_count.__setitem__(0, delivered_count[0] + 1),
            diagnostic=diag2,
        )
        self.assertEqual(delivered_count[0], 2)
        self.assertEqual(diag2.facts, {'tool_output_steered': True, 'tool_steer_chunks': 1})
        self.assertEqual(len(actor.steered_prompts), 3)

        # 2. P0-1 覆盖：阶段一串行等待退出、阶段二 redraw/paste OSError、阶段三末笔释放前退出，均统一抛 native_tool_steer_failed。
        def make_fail_case(mode):
            c_local = tui_caller_tools.CallerTools(self.root, normalized_tools)
            self.addCleanup(c_local.close)
            c_local.native_turn_expired = lambda *a, **kw: False
            p_local = DrivenProjection(busy_val=(mode != 'redraw_oserror'))
            cf0 = c_local.folder / 'call-0.json'
            cf0.write_text('{}', encoding='utf-8')
            calls_local = ([{'id': 'f0', 'name': 'Read', 'args': {}}, {'id': 'f1', 'name': 'Read', 'args': {}}]
                           if mode == 'phase1_exit' else [{'id': 'f0', 'name': 'Read', 'args': {}}])
            c_local.batch = {'calls': calls_local, 'bound': {0: cf0}, 'results': None}
            c_local._bind = lambda: None
            step_n = [0]

            def on_adv(t):
                step_n[0] += 1
                if mode == 'phase1_exit':
                    raise InputError('agy_tui_process_ended')
                if mode == 'paste_oserror':
                    if t.before_prompt_write is not None:
                        cb, t.before_prompt_write = t.before_prompt_write, None
                        cb()
                    raise OSError(5, 'EIO')
                if mode == 'phase3_exit':
                    if t.before_prompt_write is not None:
                        cb, t.before_prompt_write = t.before_prompt_write, None
                        cb()
                        t.pending.clear()
                        t.prompt_submit_at = None
                        p_local._queued += 1
                        return
                    # steer 已排队确认，进入阶段三尚未释放 reply-0.json 前进程退出。
                    raise InputError('agy_tui_process_ended')

            def on_red():
                if mode == 'redraw_oserror':
                    raise OSError(5, 'ioctl EIO')

            t_local = DrivenTerminal(p_local, on_advance=on_adv, on_redraw=on_red)
            a_local = object.__new__(interactive.Conversation)
            a_local.home = self.root
            a_local.resume = str(uuid4())
            a_local.after_planner = 1
            a_local.page_reader = None
            a_local.planned_calls = None
            a_local.caller = c_local
            a_local.terminal = t_local
            a_local.steered_prompts = []
            a_local.last_delivery_steered = False
            res = ([{'id': 'f0', 'name': 'Read', 'response': {'content': 'Z' * 15_000}},
                    {'id': 'f1', 'name': 'Read', 'response': {'content': 'OK'}}]
                   if mode == 'phase1_exit' else [{'id': 'f0', 'name': 'Read', 'response': {'content': 'Z' * 15_000}}])
            on_del = Mock()
            with patch.object(interactive, 'STEER_READY_SECONDS', 0.05), \
                    patch.object(interactive, 'STEER_READY_REDRAW_SECONDS', 0.0):
                with self.assertRaises(InputError) as ctx:
                    a_local._deliver(res, time.monotonic() + 5, Event(), on_del)
            self.assertEqual(str(ctx.exception), 'agy_tui_native_tool_mismatch', mode)
            self.assertEqual(ctx.exception.diagnostic_code, 'native_tool_steer_failed', mode)
            on_del.assert_not_called()

        for fail_mode in ('phase1_exit', 'redraw_oserror', 'paste_oserror', 'phase3_exit'):
            make_fail_case(fail_mode)

    def test_terminal_send_escapes_slash_commands_without_mutating_paths_or_urls(self):
        """验证 Terminal.send 对正文内斜杠命令插 U+2060 隔离，且保留相对路径/URL 并同时覆盖 steer 通道。@return 无。"""
        self.assertEqual(
            interactive.escape_slash_commands('请看 /goal 和 /learn 与 (/grill-me) 及 "/schedule"'),
            '请看 /⁠goal 和 /⁠learn 与 (/⁠grill-me) 及 "/⁠schedule"',
        )
        self.assertEqual(
            interactive.escape_slash_commands('首行\n/goal 中文/goal src/app.py ./a ../b https://a.b/goal'),
            '首行\n/⁠goal 中文/⁠goal src/app.py ./a ../b https://a.b/goal',
        )
        term = object.__new__(interactive.Terminal)
        term.recent = b'old'
        term.pending = bytearray()
        term.before_prompt_write = None
        term.prompt_submit_at = None
        term.prompt_submit_cap = None
        term.awaiting_paste_echo = False
        term.prompt_write_diagnostic = None
        raw = '正文 /goal 和 src/app.py 结束'
        term.send(raw)
        self.assertEqual(
            bytes(term.pending),
            b'\x1b[200~' + '正文 /⁠goal 和 src/app.py 结束'.encode('utf-8') + b'\x1b[201~',
        )
        # 不应篡改调用方原始字符串对象，保证 _answer() 与 transcript 原文核对一致。
        self.assertNotIn('⁠', raw)

        # 同时核验 steer 插队通道经 Terminal.send 粘贴时也执行斜杠隔离，且 steered_prompts 保留未插 U+2060 原文。
        pasted = []

        class SteerTerm:
            def __init__(self):
                self.recent = b''
                self.pending = bytearray()
                self.before_prompt_write = None
                self.prompt_submit_at = None
                self.prompt_submit_cap = None
                self.awaiting_paste_echo = False
                self.prompt_write_diagnostic = None
                self._queued = 0
                self.projection = SimpleNamespace(
                    busy=lambda: True,
                    queued_count=lambda: self._queued,
                )

            def send(self, prompt, *, before_write=None, diagnostic=None):
                interactive.Terminal.send(self, prompt, before_write=before_write, diagnostic=diagnostic)
                pasted.append(bytes(self.pending))

            def advance(self, until, cancelled):
                if self.before_prompt_write is not None:
                    cb, self.before_prompt_write = self.before_prompt_write, None
                    cb()
                if self.pending:
                    self.pending.clear()
                    self.prompt_submit_at = None
                    self._queued += 1

        actor = object.__new__(interactive.Conversation)
        actor.home = self.root
        actor.resume = str(uuid4())
        actor.after_planner = 1
        actor.caller = SimpleNamespace(native_turn_expired=lambda *a, **kw: False)
        actor.terminal = SteerTerm()
        chunk = '工具输出含 /goal 与 /schedule 与 src/app.py'
        ok, reason = actor._steer_messages((chunk,), time.monotonic() + 5, Event(), allow_fallback=True)
        self.assertTrue(ok)
        self.assertIsNone(reason)
        self.assertEqual(
            pasted,
            [b'\x1b[200~' + '工具输出含 /⁠goal 与 /⁠schedule 与 src/app.py'.encode('utf-8') + b'\x1b[201~'],
        )

    def test_retry_line_matches_161_machine_generate_and_call_with_retry(self):
        """验证 RETRY_LINE 兼容 1.5.20 run.go、1.6.1 machine_generate.go 与 CallWithRetry 的 429 重试日志。@return 无。"""
        samples = [
            b'I1220 09:00:01.123456 1234 run.go:420] Run: attempt 1 failed (transport error (ResourceExhausted, HTTP 429): quota), retrying in 4s',
            b'I1220 09:00:01.123456 1234 machine_generate.go:599] Run: attempt 1 failed (transport error (ResourceExhausted, HTTP 429): quota), retrying in 4s',
            b'W1220 09:00:02.123456 1234 retry.go:88] CallWithRetry: attempt 2 failed (transport error (ResourceExhausted, HTTP 429): quota), retrying in 8s',
        ]
        for line in samples:
            self.assertEqual(
                interactive._executor_line(line),
                ('retrying', {'error_code': 'provider_rate_limit', 'provider_http_status': 429}),
                line,
            )
        non_429 = b'I1220 09:00:01.123456 1234 machine_generate.go:599] Run: attempt 1 failed (transport error (Unavailable, HTTP 503): busy), retrying in 4s'
        self.assertEqual(interactive._executor_line(non_429), ('retrying', {}))

        # 端到端通过 AttemptDiagnostics.failure() 读取真实 cli-*.log，核实 1.6.1 普通 429 产出上游 429 而不退化为 502。
        log_dir = self.root / 'retry-161-home/.gemini/antigravity-cli/log'
        log_dir.mkdir(parents=True)
        log_path = log_dir / 'cli-20261220_090001.log'
        log_path.write_bytes(samples[1] + b'\n')
        info = log_path.stat()
        diag = interactive.AttemptDiagnostics()
        diag.failure(InputError('agy_tui_process_ended'), (log_path, info.st_dev, info.st_ino, 0, set()))
        self.assertEqual(diag.facts.get('error_code'), 'provider_rate_limit')
        self.assertEqual(diag.facts.get('provider_http_status'), 429)
        self.assertEqual(diag.upstream_error(), {'code': 429, 'status': 'RESOURCE_EXHAUSTED'})

    def test_wait_terminal_ready_dismisses_startup_announcement_overlay_with_bounded_esc(self):
        """验证启动阶段出现远端公告浮层时按秒补发 Esc 且受次数上限约束，不误触空屏/忙态/报错/资格拒绝。@return 无。"""
        home = self.root / 'ann-home'
        home.mkdir()

        # 1. 命中 Enter/Esc to dismiss 浮层时发送 Esc，收到两次后解除并进入就绪。
        clock = [100.0]
        rows = ['╭──────────────╮', '│ Announcement │', '│ Enter/Esc to dismiss │', '╰──────────────╯']
        esc_sent = []
        term = SimpleNamespace(
            recent=b'Announcement',
            pending=bytearray(),
            projection=SimpleNamespace(_visible_rows=lambda: list(rows)),
        )

        def adv_dismiss(until, cancelled):
            if term.pending == bytearray(b'\x1b'):
                esc_sent.append(clock[0])
                term.pending.clear()
                if len(esc_sent) >= 2:
                    term.recent = interactive.READY
            clock[0] += 0.5

        term.advance = adv_dismiss
        with patch.object(interactive.time, 'monotonic', side_effect=lambda: clock[0]):
            interactive._wait_terminal_ready(home, None, term, {}, 120.0, Event())
        self.assertEqual(len(esc_sent), 2)
        self.assertGreaterEqual(esc_sent[1] - esc_sent[0], interactive.STARTUP_DISMISS_INTERVAL_SECONDS)

        # 2. 持续浮层最多补发 STARTUP_DISMISS_MAX_ATTEMPTS 次，不无限刷 Esc。
        clock[0] = 200.0
        esc_capped = []
        term_cap = SimpleNamespace(
            recent=b'Announcement',
            pending=bytearray(),
            projection=SimpleNamespace(_visible_rows=lambda: ['Press Enter/Esc to dismiss']),
        )

        def adv_cap(until, cancelled):
            if term_cap.pending:
                esc_capped.append(bytes(term_cap.pending))
                term_cap.pending.clear()
            clock[0] += 1.1
            if clock[0] >= until:
                raise InputError('request_deadline_exceeded')

        term_cap.advance = adv_cap
        with patch.object(interactive.time, 'monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises(InputError):
                interactive._wait_terminal_ready(home, None, term_cap, {}, 212.0, Event())
        self.assertEqual(esc_capped, [b'\x1b'] * interactive.STARTUP_DISMISS_MAX_ATTEMPTS)

        # 3. 框线浮层无明确文案时，等待满 STARTUP_DISMISS_FALLBACK_SECONDS 后触发兜底 Esc。
        clock[0] = 300.0
        fallback_times = []
        term_fb = SimpleNamespace(
            recent=b'box',
            pending=bytearray(),
            projection=SimpleNamespace(_visible_rows=lambda: ['┌──────────┐', '│ New info │', '└──────────┘']),
        )

        def adv_fb(until, cancelled):
            if term_fb.pending == bytearray(b'\x1b'):
                fallback_times.append(clock[0])
                term_fb.pending.clear()
                term_fb.recent = interactive.READY
            clock[0] += 0.5

        term_fb.advance = adv_fb
        with patch.object(interactive.time, 'monotonic', side_effect=lambda: clock[0]):
            interactive._wait_terminal_ready(home, None, term_fb, {}, 320.0, Event())
        self.assertEqual(len(fallback_times), 1)
        self.assertGreaterEqual(fallback_times[0] - 300.0, interactive.STARTUP_DISMISS_FALLBACK_SECONDS)

        # 4. 空屏、忙态、错误卡与资格拒绝均不得发送 Esc。
        blocked_screens = [
            [],
            ['Thinking... esc to cancel', 'Enter/Esc to dismiss'],
            ['⚠ agent executor error: failed', 'Enter/Esc to dismiss'],
            ['Error ID: 12345678-1234-1234-1234-123456789abc-1', 'Enter/Esc to dismiss'],
            ['Account ineligible for service', 'Enter/Esc to dismiss'],
            ['Please verify your account to continue', 'Enter/Esc to dismiss'],
        ]
        for screen_rows in blocked_screens:
            blocked_term = SimpleNamespace(
                projection=SimpleNamespace(_visible_rows=lambda r=screen_rows: r),
            )
            self.assertFalse(interactive._startup_overlay_dismissible(blocked_term, stalled=True), screen_rows)

    def test_structured_output_parkable_uses_30s_hot_wait_while_other_tools_keep_150s(self):
        """验证纯 StructuredOutput 可停放轮使用 30s 短热等，其余工具与非停放轮保持 150s。@return 无。"""
        self.assertEqual(tui_supervisor.MCP_HOT_WAIT_SECONDS, 150)
        self.assertEqual(tui_supervisor.STRUCTURED_OUTPUT_HOT_WAIT_SECONDS, 30)

        def run_case(calls, *, messages_history=True):
            # 以真实 TuiSupervisor 停放循环测行为：将 30s 常量缩至 0.05s、150s 缩至 0.4s 区分两条分支。
            scope_root = self.root / f'so-{uuid4().hex[:8]}'
            scope_root.mkdir()
            supervisor = tui_supervisor.TuiSupervisor.__new__(tui_supervisor.TuiSupervisor)
            supervisor.config = {'account_id': 1, 'environment_id': 'e' * 32, 'environment_generation': 1,
                                 'max_workers': 2, 'proxy_url': None}
            supervisor.root = scope_root
            supervisor.sessions = scope_root / 'sessions'
            supervisor.sessions.mkdir()
            supervisor.condition = tui_supervisor.threading.Condition()
            supervisor.diagnostic_lock = tui_supervisor.threading.Lock()
            supervisor.jobs = {}
            supervisor.finished = tui_supervisor.deque(maxlen=16)
            supervisor.receipts = tui_supervisor.OrderedDict()
            supervisor.controls = {}
            supervisor.attached = set()
            supervisor.idle = tui_supervisor.OrderedDict()
            supervisor.running = 0
            supervisor.reaping = []
            supervisor.closed = False
            supervisor.revision = 'd' * 64
            supervisor.relay = None
            supervisor.refresh_snapshot = None
            supervisor.credential_generation = 1
            supervisor.credential_identity = b'y' * 32
            supervisor.pool = SimpleNamespace(acquire=lambda: os.dup(0))
            events = []
            supervisor.emit = lambda kind, req_id=None, **fields: events.append({'type': kind, 'request_id': req_id, **fields})
            tool_defs = [{'name': c['name'], 'description': '测试工具', 'inputSchema': {'type': 'object'}}
                         for c in calls]
            finished = Event()

            created = []

            class HoldActor(FixtureActor):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    self.closed = False
                    created.append(self)

                def close(self):
                    self.closed = True
                    super().close()

                def ask(self, prompt, until, cancelled, *, before_write=None, diagnostic=None, **kwargs):
                    if before_write:
                        before_write()
                    self.calls = calls
                    return {'text': '', 'calls': list(calls), 'usage': {}, 'session': self.resume,
                            'worker_id': 'worker-so', 'step': 2, 'user_step': 1}

            def fake_module():
                return SimpleNamespace(
                    SOURCE_VERSION='1.5.20',
                    TEXT_PROJECTION=False, TOOL_PROJECTION=False, TOOL_TEXT_FOLLOWUP=True,
                    TOOL_SYSTEM_REMINDER=True, TRACKS_SUBMISSION=True, ATTEMPT_DIAGNOSTICS=True,
                    SYSTEM_PROMPT_POLICY=True, CLIENT_HISTORY=True, NATIVE_HISTORY=True,
                    CURRENT_IMAGES=True, ATTACHMENT_RECOVERY=True, AUTO_COMPACT=True,
                    MANAGED_REFRESH=True,
                    Conversation=HoldActor,
                    AttemptDiagnostics=interactive.AttemptDiagnostics,
                    editor_prompt=interactive.editor_prompt,
                    plain_text=interactive.plain_text,
                    combine_text=interactive.combine_text,
                    native_text=interactive.native_text,
                    text_turn=interactive.text_turn,
                    tool_definitions=lambda body: tool_defs,
                )

            req_id = str(uuid4())
            scope = hashlib.sha256(req_id.encode()).hexdigest()
            contents = [{'role': 'user', 'parts': [{'text': '请输出结构化结果'}]}]
            value = {
                'request_id': req_id, 'api_token_id': 1, 'account_id': 1,
                'environment_id': 'e' * 32, 'environment_generation': 1,
                'credential_snapshot': {'account_id': 1, 'credential_generation': 1,
                                        'access_token': 'at-1',
                                        'expires_at': int((time.time() + 600) * 1000),
                                        'email': 'u@example.invalid'},
                'model': 'gemini-3-flash', 'native_model': 'MODEL_GEMINI_3_FLASH',
                'body': {'contents': contents, 'tools': [{'functionDeclarations': [
                    {'name': c['name'], 'description': '测试工具', 'parameters': {'type': 'object'}}
                    for c in calls]}]},
                'input_prefix': (1, tui_supervisor._history_key(contents)),
                'generation_config': {}, 'tool_definitions': tool_defs, 'current_images': [],
                'prior_history': [], 'history_reminder': '', 'tui_projection': False,
                'messages_history': messages_history, 'capture_enabled': False, 'policy_report': None,
                'agent_system': '', 'agent_system_sha256': None, 'applied_reminder': None,
                'effective_progress_prompt': None, 'effective_subagent_prompt': None,
                'allow_empty_suggestion': False, 'history_prompt_key': False,
                'prompt_sha256': hashlib.sha256(b'so').hexdigest(), 'plain_input_key': None,
                'requested_safety_settings': [], 'auto_compact_override': '',
            }
            cancelled = Event()
            run_scope = scope if messages_history else None
            job = tui_supervisor.TurnJob(1, cancelled, value, time.monotonic() + 10,
                                         run_scope, supervisor.revision,
                                         checkpoint_scope=run_scope)
            if run_scope:
                supervisor.attached.add(run_scope)
            supervisor.jobs[req_id] = job
            chosen = (None, 'builtin', supervisor.revision, fake_module(), None)
            started = time.monotonic()
            t = tui_supervisor.threading.Thread(
                target=lambda: (supervisor._execute(value, '请输出结构化结果', time.monotonic() + 10,
                                                    run_scope, cancelled, chosen), finished.set()),
                daemon=True,
            )
            with patch.object(tui_supervisor, 'STRUCTURED_OUTPUT_HOT_WAIT_SECONDS', 0.05), \
                    patch.object(tui_supervisor, 'MCP_HOT_WAIT_SECONDS', 0.4):
                t.start()
                parked_fast = finished.wait(0.22)
                elapsed = time.monotonic() - started
                if not parked_fast:
                    cancelled.set()
                    with supervisor.condition:
                        supervisor.condition.notify_all()
                    finished.wait(2)
            finalized = [e for e in events if e['type'] == 'job_finalized']
            state_file = supervisor.sessions / scope / 'session.json'
            state = json.loads(state_file.read_text()) if state_file.is_file() else None
            return parked_fast, elapsed, finalized, state, (created[0] if created else None), req_id

        # 1. 纯 StructuredOutput + 可停放：在 0.05s 快速热等到期并真实落盘停放检查点、关闭活进程。
        parked, elapsed, finalized, state, actor, req_id = run_case(
            [{'id': 'so-1', 'name': 'StructuredOutput', 'args': {'ok': True}}],
            messages_history=True,
        )
        self.assertTrue(parked, f'StructuredOutput 应在短热等窗口内自动停放, elapsed={elapsed:.3f}')
        self.assertEqual(len(finalized), 1, finalized)
        self.assertEqual(finalized[0].get('status'), 'completed', finalized[0])
        self.assertEqual((finalized[0].get('history_closed') or {}).get('request_id'), req_id, finalized[0])
        self.assertEqual((finalized[0].get('tui_diagnostic') or {}).get('tool_park_reason'), 'hot_wait', finalized[0])
        self.assertIsNotNone(actor)
        self.assertTrue(actor.closed)
        self.assertIsNotNone(state)
        self.assertEqual(state.get('phase'), 'empty')
        self.assertIn('parked_tool', state)
        self.assertEqual([c['name'] for c in state['parked_tool']['calls']], ['StructuredOutput'])

        # 2. 非 StructuredOutput 工具、混合工具批次、不可停放轮均不得在短窗口内停放或退出。
        for label, calls, mh in [
            ('bash', [{'id': 'b-1', 'name': 'Bash', 'args': {'cmd': 'ls'}}], True),
            ('mixed', [{'id': 'so-2', 'name': 'StructuredOutput', 'args': {}},
                       {'id': 'b-2', 'name': 'Bash', 'args': {}}], True),
            ('non_parkable', [{'id': 'so-3', 'name': 'StructuredOutput', 'args': {}}], False),
        ]:
            parked_other, elapsed_other, _, _, _, _ = run_case(calls, messages_history=mh)
            self.assertFalse(parked_other, f'{label} 不应命中 30s 短热等窗口, elapsed={elapsed_other:.3f}')

    def test_steer_backend_undelivered_barrier_early_transcript_log_failure_and_timeout(self):
        """真实原厂子进程模式下，_steer_messages 须等待 messages/undelivered 落盘或转录确认再推进，并在发送失败日志/超时时写前失败。@return 无。"""
        normalized_tools = interactive.tool_definitions({'tools': [{'functionDeclarations': [TOOL]}]})

        def make_real_like_actor(on_advance):
            caller = tui_caller_tools.CallerTools(self.root, normalized_tools)
            self.addCleanup(caller.close)
            caller.native_turn_expired = lambda *a, **kw: False
            session = str(uuid4())
            home = self.root / f'home-{session[:8]}'
            home.mkdir(parents=True, exist_ok=True)
            log_dir = home / '.gemini/antigravity-cli/log'
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / 'cli-20261221.log'
            log_file.write_bytes(b'I1221 02:22:00.000000 1 store.go:1] old line\n')

            class RealLikeTerm:
                def __init__(self):
                    self.process = SimpleNamespace(poll=lambda: None)
                    self.pending = bytearray()
                    self.prompt_submit_at = None
                    self.prompt_submit_cap = None
                    self.awaiting_paste_echo = False
                    self.before_prompt_write = None
                    self.has_error_card = False
                    self._queued = 0
                    self.ticks = 0
                    self.sent_events = []
                    self.projection = SimpleNamespace(
                        busy=lambda: True,
                        queued_count=lambda: self._queued,
                        _visible_rows=lambda: [],
                    )

                def redraw(self):
                    pass

                def send(self, piece, *, before_write=None, diagnostic=None):
                    self.sent_events.append((self.ticks, piece))
                    self.before_prompt_write = before_write
                    self.pending.extend(piece.encode('utf-8'))
                    self.prompt_submit_at = time.monotonic()

                def advance(self, until, cancelled):
                    self.ticks += 1
                    if self.before_prompt_write is not None:
                        cb, self.before_prompt_write = self.before_prompt_write, None
                        cb()
                        self.pending.clear()
                        self.prompt_submit_at = None
                        self._queued += 1
                    on_advance(self, home, session, log_file)
                    return False

            actor = object.__new__(interactive.Conversation)
            actor.home = home
            actor.work = home
            actor.resume = session
            actor.after_planner = 1
            actor.page_reader = None
            actor.planned_calls = None
            actor.caller = caller
            actor.terminal = RealLikeTerm()
            actor.steered_prompts = []
            actor.steered_image_counts = []
            actor.attachment_bar_dirty = False
            actor.last_delivery_steered = False
            actor.last_delivery_reminder_steered = False
            return actor, home, session, log_file

        # 1. 多片 steer：必须忽略基线旧文件、等第 1 片 undelivered 落盘后才粘贴第 2 片，并等第 2 片落盘后才返回。
        def on_multi_chunk(term, home, session, _log):
            undel = home / '.gemini/antigravity-cli/brain' / session / '.system_generated/messages/undelivered'
            undel.mkdir(parents=True, exist_ok=True)
            if term.ticks == 3:
                (undel / 'msg-1').write_text('', encoding='utf-8')
            elif term.ticks == 6:
                (undel / 'msg-2').write_text('', encoding='utf-8')

        actor1, home1, session1, log1 = make_real_like_actor(on_multi_chunk)
        # 写入一条早于 steer 的历史失败日志与一个基线旧 undelivered 标记，均不得误触发。
        with log1.open('ab') as fh:
            fh.write(b'E1221 02:21:00.000000 1 store.go:1] Mid-turn SendUserMessage failed: stale\n')
        undel1 = home1 / '.gemini/antigravity-cli/brain' / session1 / '.system_generated/messages/undelivered'
        undel1.mkdir(parents=True, exist_ok=True)
        (undel1 / 'pre-existing').write_text('', encoding='utf-8')
        ok, fb = actor1._steer_messages(('chunk-A', 'chunk-B'), time.monotonic() + 5, Event(), allow_fallback=False)
        self.assertEqual((ok, fb), (True, None))
        # 第 1 片在 tick=0 发送，第 2 片必须在 tick>=3（msg-1 落盘）之后才发送，最终在 tick>=6 返回。
        self.assertEqual(len(actor1.terminal.sent_events), 2)
        self.assertGreaterEqual(actor1.terminal.sent_events[1][0], 3)
        self.assertGreaterEqual(actor1.terminal.ticks, 6)

        # 2. 若 undelivered 在轮询间隙已被消费、但 transcript_full.jsonl 已写入 step>after_planner 的对应 USER_INPUT，亦立即放行。
        def on_early_transcript(term, home, session, _log):
            if term.ticks == 2:
                tf = home / '.gemini/antigravity-cli/brain' / session / '.system_generated/logs/transcript_full.jsonl'
                tf.parent.mkdir(parents=True, exist_ok=True)
                row = {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                       'content': '<USER_REQUEST>\nearly-consumed\n</USER_REQUEST>\n'}
                tf.write_text(json.dumps(row) + '\n', encoding='utf-8')

        actor2, _, _, _ = make_real_like_actor(on_early_transcript)
        self.assertEqual(
            actor2._steer_messages(('early-consumed',), time.monotonic() + 5, Event(), allow_fallback=False),
            (True, None),
        )
        self.assertEqual(actor2.terminal.ticks, 2)

        # 3. 后端异步写入期间 CLI 日志记录 Mid-turn SendUserMessage failed: 时，立即 fail-closed 抛 native_tool_steer_failed。
        def on_send_failed(term, _home, _session, log_file):
            if term.ticks == 2:
                with log_file.open('ab') as fh:
                    fh.write(b'E1221 02:22:39.000000 1 store.go:456] Mid-turn SendUserMessage failed: rpc error\n')

        actor3, _, _, _ = make_real_like_actor(on_send_failed)
        with self.assertRaises(InputError) as err3:
            actor3._steer_messages(('will-fail',), time.monotonic() + 5, Event(), allow_fallback=False)
        self.assertEqual(str(err3.exception), 'agy_tui_native_tool_mismatch')
        self.assertEqual(err3.exception.diagnostic_code, 'native_tool_steer_failed')
        self.assertEqual(actor3.terminal.ticks, 2)

        # 4. 既无 undelivered 落盘也无转录确认且超过后端确认窗时，抛 native_tool_steer_timeout（不释放 MCP）。
        actor4, _, _, _ = make_real_like_actor(lambda *_a: time.sleep(0.01))
        with patch.object(interactive, 'STEER_BACKEND_ACK_SECONDS', 0.03):
            with self.assertRaises(InputError) as err4:
                actor4._steer_messages(('never-persisted',), time.monotonic() + 5, Event(), allow_fallback=False)
        self.assertEqual(str(err4.exception), 'agy_tui_native_tool_mismatch')
        self.assertEqual(err4.exception.diagnostic_code, 'native_tool_steer_timeout')

        # 5. 端到端 _deliver 混合确认：首片经转录提前确认、次片经 undelivered 落盘确认，
        # 末笔 MCP 必须在次片落盘后才写出 reply-* 且 on_delivered 仅触发一次。
        giant_two_chunks = ('A' * 120_000) + '\n' + ('B' * 120_000)
        mixed_results = [{'id': 'c-mix', 'name': 'Read', 'response': {'content': giant_two_chunks}}]
        expected_plan = tui_caller_tools.plan_steer(mixed_results)
        self.assertIsNotNone(expected_plan)
        self.assertEqual(len(expected_plan.chunks), 2)
        reply_seen_tick = []

        def on_mixed_deliver(term, home, session, _log):
            # 模拟 stdio 确认 sent-*；首次观测到 reply-* 时，第 2 片 undelivered 标记必须已经落盘。
            undel = home / '.gemini/antigravity-cli/brain' / session / '.system_generated/messages/undelivered'
            for rf in sorted(actor5.caller.folder.glob('reply-*')):
                if not reply_seen_tick:
                    self.assertTrue((undel / 'msg-chunk-2').exists())
                    reply_seen_tick.append(term.ticks)
                sf = actor5.caller.folder / ('sent-' + rf.name[6:])
                if not sf.exists():
                    sf.write_text('', encoding='utf-8')
            if term.ticks == 2:
                # 首片在轮询间隙已被消费，仅经 transcript_full.jsonl 确认（undelivered 为空）。
                tf = home / '.gemini/antigravity-cli/brain' / session / '.system_generated/logs/transcript_full.jsonl'
                tf.parent.mkdir(parents=True, exist_ok=True)
                row = {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                       'content': f'<USER_REQUEST>\n{expected_plan.chunks[0]}\n</USER_REQUEST>\n'}
                tf.write_text(json.dumps(row) + '\n', encoding='utf-8')
            elif term.ticks == 5:
                # 次片仅通过 messages/undelivered 落盘确认（转录尚无次片）。
                undel.mkdir(parents=True, exist_ok=True)
                (undel / 'msg-chunk-2').write_text('', encoding='utf-8')

        actor5, _, _, _ = make_real_like_actor(on_mixed_deliver)
        cf = actor5.caller.folder / 'call-mix.json'
        cf.write_text('{}', encoding='utf-8')
        actor5.caller.batch = {'calls': [{'id': 'c-mix', 'name': 'Read', 'args': {}}], 'bound': {0: cf}, 'results': None}
        delivered_cb = Mock()
        diag5 = SimpleNamespace(facts={})
        actor5._deliver(mixed_results, time.monotonic() + 5, Event(), delivered_cb, diagnostic=diag5)
        delivered_cb.assert_called_once()
        self.assertEqual(len(actor5.steered_prompts), 2)
        self.assertEqual(diag5.facts.get('tool_steer_chunks'), 2)
        self.assertEqual(len(actor5.terminal.sent_events), 2)
        self.assertGreaterEqual(actor5.terminal.sent_events[1][0], 2)
        self.assertTrue(reply_seen_tick)
        self.assertGreater(reply_seen_tick[0], 5)

    def test_tool_definitions_accepts_validated_and_any_with_builtin_and_null_schema_compat(self):
        """Gemini functionCallingConfig.mode=VALIDATED/ANY 应按 AUTO 等价放行并支持 allowedFunctionNames，同时兼容 null schema 与内置工具白名单忽略，未知枚举/工具继续拒绝。@return 无。"""
        second = {'name': 'Bash', 'description': 'run bash',
                  'parametersJsonSchema': {'type': 'object', 'properties': {'cmd': {'type': 'string'}}}}
        null_param_tool = {'name': 'Ping', 'description': 'ping', 'parameters': None}
        null_json_tool = {'name': 'Pong', 'description': 'pong', 'parametersJsonSchema': None}
        base_tools = [
            {'googleSearch': {}},
            {'urlContext': {}, 'codeExecution': {}, 'functionDeclarations': [TOOL, second, null_param_tool, null_json_tool]},
            {'google_search': {}, 'googleSearchRetrieval': {}, 'url_context': {}, 'code_execution': {}},
        ]

        # 1. VALIDATED 与 ANY 均支持全量放行、null schema 归一化及 allowedFunctionNames 过滤
        for mode in ('VALIDATED', 'ANY'):
            all_items = tui_caller_tools.tool_definitions({
                'tools': base_tools,
                'toolConfig': {'functionCallingConfig': {'mode': mode}},
            })
            self.assertEqual([item['name'] for item in all_items], ['Read', 'Bash', 'Ping', 'Pong'], mode)
            for item in all_items[2:]:
                self.assertEqual(item['inputSchema'], {'type': 'object', 'properties': {}}, mode)
            filtered = tui_caller_tools.tool_definitions({
                'tools': base_tools,
                'toolConfig': {'functionCallingConfig': {'mode': mode, 'allowedFunctionNames': ['Bash', 'Ping']}},
            })
            self.assertEqual([item['name'] for item in filtered], ['Bash', 'Ping'], mode)
            with self.assertRaises(InputError) as missing_ctx:
                tui_caller_tools.tool_definitions({
                    'tools': base_tools,
                    'toolConfig': {'functionCallingConfig': {'mode': mode, 'allowedFunctionNames': ['MissingTool']}},
                })
            self.assertEqual(str(missing_ctx.exception), 'unsupported_gemini_tool_mode')
            self.assertEqual(missing_ctx.exception.field, '/body/toolConfig/functionCallingConfig/allowedFunctionNames')

        # 2. 仅传内置工具（无 functionDeclarations）返回空 MCP 声明，不报 400
        self.assertEqual(tui_caller_tools.tool_definitions({'tools': [{'googleSearch': {}}, {'urlContext': {}}]}), [])

        # 3. NONE 仍返回空列表；未知枚举、非法内置工具值与未知工具键继续严格拒绝
        self.assertEqual(tui_caller_tools.tool_definitions({
            'tools': base_tools,
            'toolConfig': {'functionCallingConfig': {'mode': 'NONE'}},
        }), [])
        with self.assertRaises(InputError) as ctx:
            tui_caller_tools.tool_definitions({
                'tools': base_tools,
                'toolConfig': {'functionCallingConfig': {'mode': 'UNKNOWN_MODE'}},
            })
        self.assertEqual(str(ctx.exception), 'unsupported_gemini_tool_mode')
        self.assertEqual(ctx.exception.field, '/body/toolConfig/functionCallingConfig/mode')
        with self.assertRaises(InputError) as bad_builtin:
            tui_caller_tools.tool_definitions({'tools': [{'googleSearch': 'invalid'}]})
        self.assertEqual(bad_builtin.exception.field, '/body/tools/0')
        with self.assertRaises(InputError) as unknown_tool:
            tui_caller_tools.tool_definitions({'tools': [{'unknownBuiltin': {}}]})
        self.assertIn('unsupported_gemini_field', str(unknown_tool.exception))


class PdfSupportTests(TestCase):
    """覆盖独立 PDF 渲染器预算/降档/进程组清理，以及忙态 steer 挂图与 _answer 媒体数量核验。"""

    def setUp(self):
        """建立隔离临时目录。@return 无。"""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_pdf_render_budget_fallback_framing_and_missing_dependency(self):
        """核对三档分辨率、超页额截断提示、超字节 72 DPI 降档重试、帧解码与缺 pypdfium2 实跑 -I -B 子进程。@return 无。"""
        import base64
        import struct
        from agy_runtime import pdf_render

        self.assertEqual(pdf_render._select_profile(1), (144, 1568))
        self.assertEqual(pdf_render._select_profile(10), (144, 1568))
        self.assertEqual(pdf_render._select_profile(11), (108, 1280))
        self.assertEqual(pdf_render._select_profile(30), (108, 1280))
        self.assertEqual(pdf_render._select_profile(31), (96, 1024))

        png_bytes = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )
        # 1. 合法二进制帧解码与超上限拒绝
        valid_payload = struct.pack('>II', 5, 2) + struct.pack('>I', len(png_bytes)) + png_bytes + struct.pack('>I', len(png_bytes)) + png_bytes
        self.assertEqual(pdf_render._decode_frames(valid_payload, 10, 4096, '/body/contents'), (5, [png_bytes, png_bytes]))
        with self.assertRaises(InputError) as over_ctx:
            pdf_render._decode_frames(valid_payload, 10, len(png_bytes), '/body/contents')
        self.assertEqual(str(over_ctx.exception), 'pdf_conversion_limit')
        self.assertEqual(over_ctx.exception.diagnostic_code, 'pdf_output_bytes')

        # 2. PdfBudget 首档超字节时按 72 DPI / 896px 降档重试一次，且共享同一单轮累计截止时间与截断提示
        seen_calls = []

        def fake_render(raw, *, max_pages, dpi, max_edge, max_output_bytes, until, render_deadline, cancelled, field):
            seen_calls.append((dpi, max_edge, render_deadline))
            if dpi == 0:
                raise InputError('pdf_conversion_limit', field=field, diagnostic_code='pdf_output_bytes')
            return 130, [png_bytes] * max_pages

        budget = pdf_render.PdfBudget(max_pages=2)
        with patch.object(pdf_render, 'render_pdf_bytes', side_effect=fake_render):
            res = budget.render(b'%PDF-1.4\nok', display_name='huge.pdf', field='/body/contents/0/parts/0/inlineData/data')
        self.assertEqual(len(seen_calls), 2)
        self.assertEqual((seen_calls[0][0], seen_calls[0][1]), (0, 0))
        self.assertEqual((seen_calls[1][0], seen_calls[1][1]), (pdf_render.PDF_FALLBACK_DPI, pdf_render.PDF_FALLBACK_MAX_EDGE))
        # 首档与降档重试必须共用首次冻结的同一 render_deadline，绝不重置计时。
        self.assertIsNotNone(seen_calls[0][2])
        self.assertEqual(seen_calls[0][2], seen_calls[1][2])
        self.assertEqual(budget.clone().deadline, seen_calls[0][2])
        self.assertEqual(res.total_pages, 130)
        self.assertEqual(res.rendered_pages, 2)
        self.assertIn('huge.pdf', res.truncation_note)
        self.assertIn('130', res.truncation_note)
        self.assertIn('1–2', res.truncation_note)
        # 配额耗尽后同轮下一份 PDF 直接抛 pdf_conversion_limit
        with self.assertRaises(InputError) as exhausted:
            budget.render(b'%PDF-1.4\nsecond', field='/body/contents/0/parts/1/inlineData/data')
        self.assertEqual(str(exhausted.exception), 'pdf_conversion_limit')

        # 3. 无 pypdfium2 环境下真实启动 python3 -I -B pdf_render.py，确认返回 agy_pdf_renderer_unavailable
        try:
            import pypdfium2  # noqa: F401
            has_pypdfium2 = True
        except ImportError:
            has_pypdfium2 = os.path.isdir(pdf_render.PDF_TRUSTED_SITE)
        if not has_pypdfium2:
            with self.assertRaises(InputError) as unavail:
                pdf_render.render_pdf_bytes(b'%PDF-1.4\nminimal')
            self.assertEqual(str(unavail.exception), 'agy_pdf_renderer_unavailable')

    def test_pdf_render_killpg_cleans_subprocess_on_cancel_and_timeout(self):
        """取消事件与单轮累计超时触发时，render_pdf_bytes 均须通过 killpg(SIGKILL) 终止并回收新会话子进程。@return 无。"""
        import base64
        import struct
        import subprocess
        import sys
        from agy_runtime import pdf_render

        pid_box = []
        real_popen = subprocess.Popen

        def slow_popen(cmd, **kwargs):
            self.assertTrue(kwargs.get('start_new_session'))
            self.assertNotIn('preexec_fn', kwargs)
            proc = real_popen(
                [sys.executable, '-I', '-B', '-c', 'import sys, time; sys.stdin.read(); time.sleep(30)'],
                stdin=kwargs['stdin'], stdout=kwargs['stdout'], stderr=kwargs['stderr'],
                start_new_session=True,
            )
            pid_box.append(proc.pid)
            return proc

        # 1. 取消事件即时终止子进程组并抛 request_cancelled
        cancel = Event()
        timer = tui_supervisor.threading.Timer(0.15, cancel.set)
        timer.start()
        try:
            with patch.object(pdf_render.subprocess, 'Popen', side_effect=slow_popen):
                with self.assertRaises(InputError) as ctx:
                    pdf_render.render_pdf_bytes(b'%PDF-1.4\nslow', cancelled=cancel)
        finally:
            timer.cancel()
        self.assertEqual(str(ctx.exception), 'request_cancelled')
        self.assertEqual(len(pid_box), 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid_box[0], 0)

        # 2. 单轮累计超时：PdfBudget 冻结 0.28s 窗口，首份慢 PDF 耗时 0.16s 成功，第二份再耗 0.25s 突破累计窗口被强杀并抛 pdf_conversion_limit。
        png_bytes = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )
        valid_frame = struct.pack('>III', 1, 1, len(png_bytes)) + png_bytes
        frame_hex = valid_frame.hex()
        timeout_pids = []

        def paced_popen(cmd, **kwargs):
            idx = len(timeout_pids)
            delay = 0.14 if idx == 0 else 5.0
            script = (
                f'import sys, time; sys.stdin.buffer.read(); time.sleep({delay}); '
                f'sys.stdout.buffer.write(bytes.fromhex({frame_hex!r})); sys.stdout.buffer.flush()'
            )
            proc = real_popen(
                [sys.executable, '-I', '-B', '-c', script],
                stdin=kwargs['stdin'], stdout=kwargs['stdout'], stderr=kwargs['stderr'],
                start_new_session=True,
            )
            timeout_pids.append(proc.pid)
            return proc

        budget = pdf_render.PdfBudget(timeout_seconds=0.28)
        started = time.monotonic()
        with patch.object(pdf_render.subprocess, 'Popen', side_effect=paced_popen):
            first = budget.render(b'%PDF-1.4\nfirst', until=time.monotonic() + 10)
            self.assertEqual(first.rendered_pages, 1)
            with self.assertRaises(InputError) as timeout_ctx:
                budget.render(b'%PDF-1.4\nsecond', until=time.monotonic() + 10)
        elapsed = time.monotonic() - started
        self.assertEqual(str(timeout_ctx.exception), 'pdf_conversion_limit')
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(timeout_pids), 2)
        with self.assertRaises(ProcessLookupError):
            os.kill(timeout_pids[1], 0)

    def test_busy_steer_attaches_images_verifies_transcript_media_and_forbids_raw_fallback(self):
        """忙态 steer 挂图先于首片贴图并核验 transcript USER_INPUT.media 数量；贴图失败禁止降级回裸 MCP。@return 无。"""
        from agy_runtime import tui_caller_tools, tui_history

        png_b64 = (
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )
        steer_img = {'type': 'image', 'mimeType': 'image/png', 'data': png_b64}
        normalized_tools = interactive.tool_definitions({'tools': [{'functionDeclarations': [TOOL]}]})

        # 1. plan_steer 遇到 _steer_images 必生成 SteerPlan，MCP 侧清理内部字段
        tool_batch = [{
            'id': 'c-pdf', 'name': 'Read',
            'response': {'result': [{'type': 'text', 'text': 'ok'}, {'type': 'document', 'source': {'type': 'attachment', 'images': [1, 2]}}]},
            '_steer_images': [steer_img, steer_img],
            '_steer_notes': ['[提示：测试截断]'],
        }]
        plan = tui_caller_tools.plan_steer(tool_batch)
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan.steer_images), 2)
        self.assertNotIn('_steer_images', plan.mcp_results[0])
        self.assertNotIn('_steer_notes', plan.mcp_results[0])
        self.assertIn('第 1-2 张图片附件', plan.steer_text)
        self.assertIn('[提示：测试截断]', plan.steer_text)

        # 2. _deliver 阶段二先 attach_images 再写 steer 切片，并设置 attachment_bar_dirty 与 steered_image_counts
        events_order = []

        class FakeTerm:
            def __init__(self):
                self.pending = bytearray()
                self.prompt_submit_at = None
                self.prompt_submit_cap = None
                self.awaiting_paste_echo = False
                self.before_prompt_write = None
                self.has_error_card = False
                self._queued = 0
                self.projection = SimpleNamespace(busy=lambda: True, queued_count=lambda: self._queued)

            def redraw(self):
                pass

            def send(self, piece, *, before_write=None, diagnostic=None):
                events_order.append(('send', piece))
                self.before_prompt_write = before_write
                self.pending.extend(piece.encode('utf-8'))
                self.prompt_submit_at = time.monotonic()

            def advance(self, until, cancelled):
                if self.before_prompt_write is not None:
                    cb, self.before_prompt_write = self.before_prompt_write, None
                    cb()
                    self.pending.clear()
                    self.prompt_submit_at = None
                    self._queued += 1
                    return False
                for rf in sorted(caller.folder.glob('reply-*')):
                    sf = caller.folder / ('sent-' + rf.name[6:])
                    if not sf.exists():
                        sf.write_text('', encoding='utf-8')
                return False

        caller = tui_caller_tools.CallerTools(self.root, normalized_tools)
        self.addCleanup(caller.close)
        caller.native_turn_expired = lambda *a, **kw: False
        c0 = caller.folder / 'call-pdf.json'
        c0.write_text('{}', encoding='utf-8')
        caller.batch = {'calls': [{'id': 'c-pdf', 'name': 'Read', 'args': {}}], 'bound': {0: c0}, 'results': None}

        actor = object.__new__(interactive.Conversation)
        actor.home = self.root
        actor.work = self.root
        actor.resume = str(uuid4())
        actor.after_planner = 1
        actor.page_reader = None
        actor.planned_calls = None
        actor.caller = caller
        actor.terminal = FakeTerm()
        actor.steered_prompts = []
        actor.steered_image_counts = []
        actor.attachment_bar_dirty = False
        actor.last_delivery_steered = False

        def fake_attach(imgs, work, term, until, cancelled, *, clear_previous=False):
            events_order.append(('attach', len(imgs), clear_previous))

        diag = SimpleNamespace(facts={})
        delivered = Mock()
        with patch.object(tui_history, 'attach_images', side_effect=fake_attach):
            actor._deliver(tool_batch, time.monotonic() + 5, Event(), delivered, diagnostic=diag)
        delivered.assert_called_once()
        self.assertEqual(events_order[0], ('attach', 2, False))
        self.assertEqual(events_order[1][0], 'send')
        self.assertTrue(actor.attachment_bar_dirty)
        self.assertEqual(actor.steered_image_counts, [2])
        self.assertEqual(diag.facts.get('tool_steer_images'), 2)

        # 3. 贴图停滞/异常时禁止降级回裸 MCP，直接抛 agy_tui_native_tool_mismatch(native_tool_steer_failed)
        caller_fail = tui_caller_tools.CallerTools(self.root, normalized_tools)
        self.addCleanup(caller_fail.close)
        caller_fail.native_turn_expired = lambda *a, **kw: False
        cf = caller_fail.folder / 'call-fail.json'
        cf.write_text('{}', encoding='utf-8')
        caller_fail.batch = {'calls': [{'id': 'c-pdf', 'name': 'Read', 'args': {}}], 'bound': {0: cf}, 'results': None}
        actor_fail = object.__new__(interactive.Conversation)
        actor_fail.home = self.root
        actor_fail.work = self.root
        actor_fail.resume = str(uuid4())
        actor_fail.after_planner = 1
        actor_fail.page_reader = None
        actor_fail.planned_calls = None
        actor_fail.caller = caller_fail
        actor_fail.terminal = FakeTerm()
        actor_fail.steered_prompts = []
        actor_fail.steered_image_counts = []
        actor_fail.attachment_bar_dirty = False
        actor_fail.last_delivery_steered = False
        on_del_fail = Mock()
        with patch.object(tui_history, 'attach_images', side_effect=tui_history.AttachmentStalled(2, 0)):
            with self.assertRaises(InputError) as fail_ctx:
                actor_fail._deliver(tool_batch, time.monotonic() + 5, Event(), on_del_fail)
        self.assertEqual(str(fail_ctx.exception), 'agy_tui_native_tool_mismatch')
        self.assertEqual(fail_ctx.exception.diagnostic_code, 'native_tool_steer_failed')
        on_del_fail.assert_not_called()
        self.assertFalse(list(caller_fail.folder.glob('reply-*')))

        # 4. _answer 校验 steer USER_INPUT.media 数量与类型，数量一致通过，缺失或数量不符抛 unverified_user_media
        home = self.root / 'steer-media-home'
        session = str(uuid4())
        transcript = home / '.gemini/antigravity-cli/brain' / session / '.system_generated/logs/transcript_full.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        model = 'gemini-3.1-pro-low'
        base_rows = [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\n读 PDF\n</USER_REQUEST>\n'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '', 'tool_calls': [{'name': 'mcp_flowercaller_Read', 'args': {'file_path': '/a.pdf'}}]},
            {'step_index': 2, 'type': 'GENERIC', 'source': 'MODEL', 'status': 'DONE', 'content': 'ok'},
        ]
        good_media = [{'mime_type': 'image/png', 'uri': 'file:///1.png'}, {'mime_type': 'image/png', 'uri': 'file:///2.png'}]
        transcript.write_text(''.join(json.dumps(r) + '\n' for r in [
            *base_rows,
            {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nsteer-pdf\n</USER_REQUEST>\n', 'media': good_media},
            {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '已看两页'},
        ]), encoding='utf-8')
        _, ans, _, _, prog = interactive._answer(
            home, session, -1, '读 PDF', model, after_planner=1,
            steered_prompts=('steer-pdf',), steered_image_counts=(2,),
        )
        self.assertEqual(ans['text'], '已看两页')
        self.assertTrue(prog.steers_confirmed)

        # media 数量不符时必须拒绝
        transcript.write_text(''.join(json.dumps(r) + '\n' for r in [
            *base_rows,
            {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nsteer-pdf\n</USER_REQUEST>\n', 'media': good_media[:1]},
            {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '只看到一页'},
        ]), encoding='utf-8')
        with self.assertRaises(InputError) as bad_media:
            interactive._answer(
                home, session, -1, '读 PDF', model, after_planner=1,
                steered_prompts=('steer-pdf',), steered_image_counts=(2,),
            )
        self.assertEqual(str(bad_media.exception), 'agy_tui_unverified_answer')
        self.assertEqual(bad_media.exception.diagnostic_code, 'unverified_user_media')

    def test_video_tool_result_steer_transcript_verification_and_media_too_large_rejection(self):
        """核对视频 tool_result 抽取与 steer 提示、_answer 放行 video/* 转录，以及忙态超限向上透传 media_too_large。@return 无。"""
        from agy_runtime import tui_caller_tools, tui_history, tui_messages_history

        vid_b64 = base64.b64encode(b'synthetic-video-payload').decode('ascii')
        ordered = [{
            'id': 'c-vid',
            'name': 'Capture',
            'response': {
                'result': [
                    {'type': 'text', 'text': '已录屏'},
                    {'type': 'video', 'source': {'type': 'base64', 'media_type': 'video/mp4', 'data': vid_b64}},
                    {'type': 'document', 'title': 'clip.mov', 'source': {'type': 'base64', 'media_type': 'video/quicktime', 'data': vid_b64}},
                ],
            },
        }]
        self.assertTrue(tui_messages_history.has_tool_result_media(ordered))
        extracted = tui_messages_history.extract_tool_result_media(ordered, contents_index=2)
        self.assertEqual(len(extracted[0]['_steer_images']), 2)
        self.assertEqual(extracted[0]['_steer_images'][0]['type'], 'video')
        self.assertEqual(
            extracted[0]['_steer_images'][0]['field'],
            '/body/contents/2/parts/0/functionResponse/response/result/1/source/data',
        )
        self.assertEqual(extracted[0]['_steer_images'][1]['mimeType'], 'video/quicktime')
        self.assertEqual(extracted[0]['response']['result'][1]['source']['video'], 1)
        self.assertEqual(extracted[0]['response']['result'][2]['source']['video'], 2)

        plan = tui_caller_tools.plan_steer(extracted)
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan.steer_images), 2)
        self.assertIn('第 1-2 个媒体附件', plan.steer_text)

        # 冷历史归档同步抽取 video 块并写入 video 编号引用
        hist_turns = [{'role': 'user', 'parts': [{'functionResponse': {'id': 'c-vid', 'name': 'Capture', 'response': ordered[0]['response']}}]}]
        archive = tui_history.client_history(hist_turns, messages=True)
        self.assertEqual([item['mimeType'] for item in archive.images], ['video/mp4', 'video/quicktime'])
        self.assertIn('"video":1', ''.join(archive.pages))
        self.assertIn('"video":2', ''.join(archive.pages))
        self.assertNotIn(vid_b64, ''.join(archive.pages))

        # _answer 对主轮与忙态 steer 的 USER_INPUT.media 均放行 video/* MIME
        home = self.root / 'video-transcript-home'
        session = '33333333-3333-4333-8333-333333333333'
        transcript = home / '.gemini/antigravity-cli/brain' / session / '.system_generated/logs/transcript_full.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        model = 'gemini-4-hydrogen-high'
        transcript.write_text(''.join(json.dumps(r) + '\n' for r in [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\n看视频\n</USER_REQUEST>\n',
             'media': [{'mime_type': 'video/mp4', 'uri': 'file:///1.mp4'}]},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '', 'tool_calls': [{'name': 'mcp_flowercaller_Capture', 'args': {}}]},
            {'step_index': 2, 'type': 'GENERIC', 'source': 'MODEL', 'status': 'DONE', 'content': 'ok'},
            {'step_index': 3, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>\nsteer-vid\n</USER_REQUEST>\n',
             'media': [{'mime_type': 'video/quicktime', 'uri': 'file:///2.mov'}]},
            {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'model': model,
             'content': '视频内容已解析'},
        ]), encoding='utf-8')
        _, ans, _, _, prog = interactive._answer(
            home, session, -1, '看视频', model, after_planner=1,
            image_count=1, steered_prompts=('steer-vid',), steered_image_counts=(1,),
        )
        self.assertEqual(ans['text'], '视频内容已解析')
        self.assertTrue(prog.steers_confirmed)

        # 忙态 _steer_messages 遇到 AttachmentTooLarge 直接透传 media_too_large，不降级或改写为 native_tool_mismatch
        conv = object.__new__(interactive.Conversation)
        conv.work = self.root
        conv.home = home
        conv.resume = session
        conv.after_planner = 1
        conv.attachment_bar_dirty = False
        conv.caller = SimpleNamespace(native_turn_expired=lambda *a, **k: False)
        conv._steer_backend_ack_enabled = lambda: False

        class _ReadyTerm:
            def __init__(self):
                self.pending = bytearray()
                self.prompt_submit_at = None
                self.projection = SimpleNamespace(
                    _visible_rows=lambda: ['─' * 24, '>', '─' * 24, '? for shortcuts'],
                    busy=lambda: True,
                    queued_count=lambda: 0,
                )
            def advance(self, *_a, **_k):
                return False

        conv.terminal = _ReadyTerm()
        err_field = '/body/contents/2/parts/0/functionResponse/response/result/1/source/data'
        with patch.object(
            tui_history, 'attach_images',
            side_effect=tui_history.AttachmentTooLarge(field=err_field),
        ):
            with self.assertRaises(tui_history.AttachmentTooLarge) as ctx:
                conv._steer_messages(
                    ('steer-vid',), time.monotonic() + 5, Event(),
                    allow_fallback=False,
                    images=extracted[0]['_steer_images'],
                )
        self.assertEqual(str(ctx.exception), 'media_too_large')
        self.assertEqual(ctx.exception.field, err_field)

        # _image_order_note 含视频时描述为媒体附件，纯图片时维持原有文案
        self.assertIn('媒体附件', tui_supervisor._image_order_note(2, 1, has_video=True))
        self.assertIn('图片', tui_supervisor._image_order_note(2, 1, has_video=False))




