"""在断网的合成原生库上回放 AstrBot 追问、停放工具和受管安装。"""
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
from agy_runtime import interactive, system_prompt, tui_supervisor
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
            delivered.append(public[-1].pop('system_reminder', None))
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

        # 通过真实 CallerTools.deliver() 序列化出 MCP reply JSON，验证最终发往原厂工具层的字节序与位置。
        caller = tui_caller_tools.CallerTools(self.root, normalized_tools)
        self.addCleanup(caller.close)
        call_file = caller.folder / 'call-001.json'
        call_file.write_text('{}', encoding='utf-8')
        caller.batch = {'calls': [CALL], 'bound': {0: call_file}, 'results': None}
        caller.accept(delivered_results)
        caller.deliver()
        reply_payload = json.loads((caller.folder / 'reply-001.json').read_bytes())
        self.assertNotIn('structuredContent', reply_payload)
        first_text = reply_payload['content'][0]['text']
        cwd_text = interactive.client_cwd_hint(active_cwd)
        lazy_text = interactive.LAZY_TOOL_HINT.strip()
        cwd_pos = first_text.find(cwd_text)
        lazy_pos = first_text.find(lazy_text)
        rem_pos = first_text.find('LONG-PROJECT-RULES-')
        self.assertGreaterEqual(cwd_pos, 0)
        self.assertGreater(lazy_pos, cwd_pos)
        self.assertGreater(rem_pos, lazy_pos)
        # 两条紧凑纠偏指引的结束偏移均必须落在原厂 10KB 截断保留的头部 4KB 窗口内。
        self.assertLess(len(first_text[:lazy_pos + len(lazy_text)].encode('utf-8')), 4096)

