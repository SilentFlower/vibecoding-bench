"""回归验证 AGY V2 监督器在裸 empty 占位检查点之后落盘 stop_history_key 时正确保留系统词身份。"""

import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Event
import time
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from agy_runtime import interactive, system_prompt, tui_supervisor


class TuiSupervisorPromptPinTests(TestCase):
    """覆盖「写前取消写回裸 empty restore -> 次轮工具取消落盘 stop_history_key -> 后续轮续接」完整链路。"""

    def _owner(self):
        """构造独立测试目录的 TuiSupervisor 实例，并在测试结束后自动关闭。@return 监督器实例。"""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tui_supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}))
        self.enterContext(patch.object(tui_supervisor, 'ImagePool'))
        self.enterContext(patch.object(tui_supervisor, 'Output'))
        self.enterContext(patch.object(tui_supervisor.token_relay, 'TokenRelay', side_effect=OSError('禁用受管代理')))
        self.enterContext(patch.object(system_prompt, '_rule', return_value=({}, system_prompt.RULE_SHA256)))
        owner = tui_supervisor.TuiSupervisor(dict(
            account_id=14, environment_id='2' * 32, environment_generation=97,
            source_sha256=interactive.SOURCE_SHA, memory_mib=0, proxy_url='', max_workers=2,
            work_root=str(root / 'work'), session_root=str(root / 'sessions'), binary_path=str(root / 'binary')))
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(owner.close)
        return owner

    def _scope_for(self, owner, client_session, *, api_token_id=3):
        """按 submit() 相同算法从 client_session 派生内部检查点作用域。@return scope 字符串。"""
        identity = [owner.config['account_id'], owner.config['environment_id'],
                    owner.config['environment_generation'], api_token_id]
        return hashlib.sha256(json.dumps([*identity, client_session]).encode()).hexdigest()

    def _submission(self, owner, contents, *, client_session, system_text, tools=True, request_id=None):
        """构造带 systemInstruction、system_prompt_policy 与工具声明的 Messages 风格提交。@return 提交字典。"""
        now = time.time_ns() // 1_000_000
        body = {
            'contents': contents,
            'systemInstruction': {'parts': [{'text': system_text}]},
        }
        if tools:
            body['tools'] = [{
                'functionDeclarations': [{
                    'name': 'read_file',
                    'description': 'Read a file',
                    'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}},
                }],
            }]
        return dict(
            schema_version=1, type='submit', request_id=request_id or str(uuid4()), api_token_id=3,
            **{key: owner.config[key] for key in ('account_id', 'environment_id', 'environment_generation')},
            credential_snapshot=dict(
                account_id=14, credential_generation=499,
                access_token='synthetic-token-gen-499',
                expires_at=now + 60000, email='acct14@example.test',
            ),
            deadline_unix_ms=now + 10000, model='gemini-4-hydrogen-low',
            native_model='MODEL_PLACEHOLDER_M527',
            client_session=client_session,
            messages_history=True,
            system_prompt_policy={
                'schema_version': 1,
                'enabled': False,
                'rule_version': 'new-api-homoglyph-v1',
                'progress_prompt': 'user_reminder',
                'subagent_prompt': 'off',
            },
            body=body,
        )

    def _wait_finalized(self, owner, request_id, events):
        """等待指定 request_id 收口并返回该请求的全部发出事件。@return (type, payload) 列表。"""
        with owner.condition:
            ok = owner.condition.wait_for(lambda: request_id in owner.finished, timeout=5)
        self.assertTrue(ok, f'请求 {request_id} 未在 5 秒内完成收口')
        return [item for item in events if item[1] == request_id]

    def test_bare_empty_restore_followed_by_closed_tool_cancel_preserves_pinned_system_prompt(self):
        """首轮写前取消写回裸 empty 占位后，次轮工具取消落盘 stop_history_key 须保留本轮系统词哈希且不锁死后续续接。@return 无。"""
        owner = self._owner()
        client_session = '4' * 64
        scope = self._scope_for(owner, client_session)
        system_text = 'You are a helpful coding assistant.\nFollow project instructions carefully.'
        prior_history = [
            {'role': 'user', 'parts': [{'text': '先检查项目结构'}]},
            {'role': 'model', 'parts': [{'text': '已检查完毕，共 3 个核心模块。'}]},
        ]
        events = []
        owner.emit = lambda kind, request_id, **payload: events.append((kind, request_id, payload))

        turn_index = {'count': 0}
        second_started = Event()
        second_can_finish = Event()

        class FakeConversation:
            def __init__(self, image, root, snapshot, proxy_url, model, ready, **options):
                self.root = root
                self.home = Path(root) / 'home'
                self.model = model
                self.ready = ready
                self.tools = options.get('tools') or []
                self.compact = options.get('compact', '')
                self.inherit_mcp = bool(self.tools)
                self.resume = ready['session'] if ready else None
                self.closed = False
                self._alive = True

            def alive(self):
                return self._alive and not self.closed

            def close(self):
                self.closed = True
                self._alive = False

            def ask(self, prompt, until, cancelled, **options):
                turn_index['count'] += 1
                idx = turn_index['count']
                if idx == 1:
                    # 模拟首轮在 attach_images / before_write 之前被用户取消（may_have_submitted=False）。
                    cancelled.set()
                    raise tui_supervisor.InputError('request_cancelled')
                if idx == 2:
                    # 模拟次轮已通过 before_write 写入，随后被取消并触发 closed_tool_cancel。
                    options['before_write']()
                    second_started.set()
                    self.assert_cancelled = second_can_finish.wait(5)
                    cancelled.set()
                    self._alive = False
                    raise tui_supervisor.InputError('request_cancelled')
                options['before_write']()
                return {
                    'session': str(uuid4()),
                    'step': 1,
                    'text': '已成功续接并处理会话。',
                    'usage': {'promptTokenCount': 100, 'candidatesTokenCount': 20, 'totalTokenCount': 120},
                }

        with patch.object(interactive, 'Conversation', FakeConversation), \
                patch.object(interactive, 'TRACKS_SUBMISSION', True), \
                patch.object(interactive, 'CLIENT_HISTORY', True), \
                patch.object(interactive, 'NATIVE_HISTORY', True), \
                patch.object(interactive, 'SYSTEM_PROMPT_POLICY', True), \
                patch.object(interactive, 'AUTO_COMPACT', True):
            # 第 1 轮：写前阶段取消，应把裸 {'phase': 'empty', ...} 写入 session.json。
            req1 = self._submission(
                owner, [*prior_history, {'role': 'user', 'parts': [{'text': '发一张图看看'}]}],
                client_session=client_session, system_text=system_text)
            owner.submit(req1)
            self._wait_finalized(owner, req1['request_id'], events)

            state_path = owner.sessions / scope / 'session.json'
            state_after_1 = json.loads(state_path.read_text(encoding='utf-8'))
            self.assertEqual(state_after_1['phase'], 'empty')
            self.assertNotIn('stop_history_key', state_after_1)
            self.assertNotIn('agent_system_sha256', state_after_1)

            # 第 2 轮：读取到裸 empty 占位后写入再取消（closed_tool_cancel），落盘 stop_history_key。
            req2 = self._submission(
                owner, [*prior_history, {'role': 'user', 'parts': [{'text': '再发一次新指令'}]}],
                client_session=client_session, system_text=system_text)
            owner.submit(req2)
            self.assertTrue(second_started.wait(5))
            second_can_finish.set()
            self._wait_finalized(owner, req2['request_id'], events)

            state_after_2 = json.loads(state_path.read_text(encoding='utf-8'))
            self.assertEqual(state_after_2['phase'], 'empty')
            self.assertIn('stop_history_key', state_after_2)
            self.assertIsInstance(state_after_2['agent_system_sha256'], str)
            self.assertEqual(len(state_after_2['agent_system_sha256']), 64)
            self.assertEqual(state_after_2['effective_progress_prompt'], 'user_reminder')
            self.assertEqual(state_after_2['effective_subagent_prompt'], 'off')

            # 第 3 轮：系统词未变的新消息必须顺利续接成功，绝不再返回 409 agy_tui_system_prompt_session_changed。
            req3 = self._submission(
                owner, [*prior_history, {'role': 'user', 'parts': [{'text': '继续处理或压缩'}]}],
                client_session=client_session, system_text=system_text)
            owner.submit(req3)
            ev3 = self._wait_finalized(owner, req3['request_id'], events)
            final3 = [p for kind, _, p in ev3 if kind == 'job_finalized']
            self.assertEqual(len(final3), 1)
            self.assertEqual(final3[0]['status'], 'completed')

            # 第 4 轮：若后续真正篡改了系统提示词，仍须严格拦截 agy_tui_system_prompt_session_changed。
            req4 = self._submission(
                owner,
                [*prior_history,
                 {'role': 'user', 'parts': [{'text': '继续处理或压缩'}]},
                 {'role': 'model', 'parts': [{'text': '已成功续接并处理会话。'}]},
                 {'role': 'user', 'parts': [{'text': '更换系统词测试'}]}],
                client_session=client_session,
                system_text='Completely different system prompt that should be rejected.',
            )
            with self.assertRaises(tui_supervisor.InputError) as ctx:
                owner.submit(req4)
            self.assertEqual(str(ctx.exception), 'agy_tui_system_prompt_session_changed')
