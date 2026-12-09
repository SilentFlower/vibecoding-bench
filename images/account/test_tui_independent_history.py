"""核对同一公开会话的新问题、旧回执和容量分别归属。"""

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest

import test_tui_session
from tui_messages import InputRejection, encode
from tui_reconnect import ReceiptCheckpoints


class IndependentHistoryTests(unittest.TestCase):
    """使用原准备、发送和回收入口验证独立执行身份。"""

    def setUp(self):
        """复用会话测试已有的合成驱动。@return 无。"""
        self.fixture = test_tui_session.SessionTests()

    def _request(self, native):
        identity = {**self.fixture._identity('independent-history'), 'native_cold_history': True,
                    'receipt_fork_session_protocol': True}
        body = {**self.fixture._body(), 'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]}
        if native:
            identity['input_format'] = 'claude_code'
            body.update(system=[{'type': 'text', 'text': "You are Claude Code, Anthropic's official CLI for Claude."}],
                        metadata={'user_id': json.dumps({'session_id': '410ebf12-e3f7-4f2f-8641-6ecba5db26ee',
                                                        'account_uuid': '', 'device_id': 'a' * 64})})
        return identity, body

    @staticmethod
    def _call(identifier):
        return {'type': 'tool_use', 'id': identifier, 'name': 'Read', 'input': {}}

    @staticmethod
    def _follow(body, call):
        result = {'type': 'tool_result', 'tool_use_id': call['id'], 'content': '合成结果 ' + call['id']}
        return {**body, 'messages': [*body['messages'], {'role': 'assistant', 'content': [call]},
                                    {'role': 'user', 'content': [result]}]}

    @staticmethod
    def _question(follow):
        return {**follow, 'messages': [*follow['messages'], {'role': 'assistant', 'content': '前一轮已回答'},
                                      {'role': 'user', 'content': '继续提交新的问题'}]}

    @staticmethod
    def _finish(handle):
        events = handle.send({})
        handle.actor.expected = None
        handle.actor.step = SimpleNamespace(stopped=True, final=[b'finished'])
        handle.completed = True
        handle.close()
        events.close()

    def test_complete_tool_history_with_cli_system_but_no_native_metadata(self):
        """公开 Messages 格式下导入完整工具历史。@return 无。"""
        with closing(self.fixture._driver(2)) as driver:
            driver.managed_oauth = driver.direct_mode = True
            identity, body = self._request(True)
            identity.pop('input_format')
            identity.pop('native_cold_history')
            body.pop('metadata')
            call = {**self._call('public-result'), 'input': {'count': 10.0, 'path': '  a.txt\n'}}
            follow = self._follow(body, call)
            with self.assertRaisesRegex(InputRejection, '^tool_history_changed$'):
                driver.prepare({**identity, 'continuation_only': True}, encode(follow))
            with closing(driver.prepare(identity, encode(follow))) as prepared:
                self.assertEqual(prepared.kind, 'new')
                opening, offered, returned = prepared.direct_options['messages']
                self.assertEqual(opening, follow['messages'][0])
                self.assertEqual(offered['content'][0]['id'], call['id'])
                self.assertEqual(offered['content'][0]['input'], call['input'])
                self.assertIs(type(offered['content'][0]['input']['count']), float)
                self.assertEqual(returned, follow['messages'][-1])

    def test_new_send_and_new_tool_keep_old_actor_and_receipt(self):
        """新问题即时准备，发送和新工具登记各自保留旧组的修订和归属。@return 无。"""
        for native in (False, True):
            with self.subTest(native=native), closing(self.fixture._driver(4)) as driver:
                driver.managed_oauth = driver.direct_mode = True
                identity, body = self._request(native)
                old_call, new_call = self._call('old'), self._call('new')
                parent = self.fixture._offered(driver.prepare(identity, encode(body)), old_call)
                revision = parent.receipt_revision
                old_follow = self._follow(body, old_call)
                question = self._question(old_follow)
                deadline = {**identity, 'deadline_unix_ms': int((time.time() + 0.5) * 1000)}
                current = driver.prepare(deadline, encode(question))
                self.assertNotEqual(current.actor.identity, parent.identity)
                self.assertEqual(current.actor.identity[:5], parent.identity)
                self.assertFalse(current.actor.fork_borrowed_slot)
                events = current.send({})
                newer = self.fixture._offered(current, new_call)
                events.close()
                self.assertEqual(driver.checkpoints.find(parent.identity, for_fork=True)[4], revision)
                self.assertFalse(parent.dead.is_set())
                for request, owner in ((old_follow, parent), (self._follow(question, new_call), newer)):
                    with closing(driver.prepare({**identity, 'continuation_only': True}, encode(request))) as late:
                        self.assertIs(late.actor, owner)
                        self.assertEqual(list(late.answers.values()), request['messages'][-1]['content'])
                for fields in ({'principal_id': 10}, {'session_id': 'different-chat'}):
                    with self.assertRaises(ValueError):
                        driver.prepare({**identity, **fields, 'continuation_only': True}, encode(old_follow))

    def test_source_restart_preserves_both_receipt_keys_and_single_consumption(self):
        """旧进程退出及事件源重启后，两组回执分别恢复且各修订只认领一次。@return 无。"""
        for native in (False, True):
            with self.subTest(native=native), TemporaryDirectory() as folder:
                identity, body = self._request(native)
                old_call, new_call = self._call('old-disk'), self._call('new-disk')
                old_follow = self._follow(body, old_call)
                question = self._question(old_follow)
                with closing(self.fixture._driver(4)) as driver:
                    driver.managed_oauth = driver.direct_mode = True
                    driver.checkpoints = ReceiptCheckpoints(folder)
                    parent = self.fixture._offered(driver.prepare(identity, encode(body)), old_call)
                    revision = parent.receipt_revision
                    parent.abort()
                    driver._retire(parent)
                    current = driver.prepare(identity, encode(question))
                    self.assertNotEqual(current.actor.identity, parent.identity)
                    events = current.send({})
                    newer = self.fixture._offered(current, new_call)
                    events.close()
                    self.assertEqual(driver.checkpoints.find(parent.identity, for_fork=True)[4], revision)
                    new_key = newer.identity
                with closing(self.fixture._driver(4)) as restarted:
                    restarted.managed_oauth = restarted.direct_mode = True
                    restarted.checkpoints = ReceiptCheckpoints(folder)
                    for follow, key in ((old_follow, parent.identity), (self._follow(question, new_call), new_key)):
                        with closing(restarted.prepare({**identity, 'continuation_only': True}, encode(follow))) as restored:
                            self.assertEqual(restored.kind, 'recovered')
                            self.assertEqual(restored.actor.identity, key)
                            events = restored.send({})
                            with restored.actor.changed:
                                restored.actor._claim_model_step(SimpleNamespace(claimed=False))
                            events.close()
                        with self.assertRaises(ValueError):
                            restarted.prepare({**identity, 'continuation_only': True}, encode(follow))

    def test_completed_cancelled_and_failed_new_questions_release_their_capacity(self):
        """连续新问题完成、取消或发送失败时，各自占用归还且旧等待者稳定。@return 无。"""
        for native in (False, True):
            with self.subTest(native=native), closing(self.fixture._driver(4)) as driver:
                driver.managed_oauth = driver.direct_mode = True
                identity, body = self._request(native)
                parent = self.fixture._offered(driver.prepare(identity, encode(body)), self._call('retained'))
                question = self._question(self._follow(body, self._call('retained')))
                for index in range(12):
                    request = {**question, 'messages': [*question['messages'][:-1],
                               {'role': 'user', 'content': '连续问题 ' + str(index)}]}
                    current = driver.prepare(identity, encode(request))
                    if index % 3 == 0:
                        self._finish(current)
                    elif index % 3 == 1:
                        current.close()
                    else:
                        events = current.send({})
                        current.close()
                        events.close()
                    self.assertEqual(driver.capacity.snapshot().in_use, 1)
                    self.assertEqual(list(driver.sessions), [parent.identity])
                    self.assertFalse(driver.waiters)

    def test_queued_questions_use_distinct_keys_and_cancel_independently(self):
        """同聊天排队问题在容量释放后分别准入，单独取消时归还等待名额。@return 无。"""
        for native in (False, True):
            for cancel_first in (False, True):
                with self.subTest(native=native, cancel_first=cancel_first), \
                        closing(self.fixture._driver(2, physical=2)) as driver, ThreadPoolExecutor(2) as pool:
                    driver.managed_oauth = driver.direct_mode = True
                    identity, body = self._request(native)
                    occupants = [driver.prepare({**identity, 'session_id': session}, encode(body))
                                 for session in ('busy-one', 'busy-two')]
                    cancelled = Event()
                    queued_identity = {**identity, 'deadline_unix_ms': int((time.time() + 2) * 1000)}
                    first = pool.submit(driver.prepare, queued_identity, encode(body), cancel_event=cancelled)
                    with driver.lock:
                        self.assertTrue(driver.lock.wait_for(lambda: len(driver.waiters) == 1, 1))
                    second_body = {**body, 'messages': [{'role': 'user', 'content': '同聊天第二个独立问题'}]}
                    second = pool.submit(driver.prepare, queued_identity, encode(second_body))
                    with driver.lock:
                        self.assertTrue(driver.lock.wait_for(lambda: len(driver.waiters) == 2, 1))
                        self.assertNotEqual(driver.waiters[0].actor_key, driver.waiters[1].actor_key)
                    if cancel_first:
                        cancelled.set()
                        with self.assertRaises(TimeoutError):
                            first.result(1)
                    for occupant in occupants:
                        occupant.close()
                    with closing(second.result(1)) as current:
                        if not cancel_first:
                            with closing(first.result(1)) as other:
                                self.assertNotEqual(current.actor.identity, other.actor.identity)
                                self.assertEqual(driver.capacity.snapshot().in_use, 2)
                    self.assertFalse(driver.waiters)
                    self.assertEqual(driver.capacity.snapshot().in_use, 0)

    def test_new_question_waits_for_real_capacity_and_preserves_dependency_slot(self):
        """普通额度满时继续排队，释放后立即准备且专用依赖位保留。@return 无。"""
        for native in (False, True):
            with self.subTest(native=native), closing(self.fixture._driver(1, physical=2)) as driver:
                driver.managed_oauth = driver.direct_mode = True
                identity, body = self._request(native)
                parent = self.fixture._offered(driver.prepare(identity, encode(body)), self._call('full'))
                question = self._question(self._follow(body, self._call('full')))
                with self.assertRaises(TimeoutError):
                    driver.prepare({**identity, 'deadline_unix_ms': int((time.time() + 0.1) * 1000)}, encode(question))
                self.assertEqual(driver.capacity.snapshot().in_use, 1)
                self.assertFalse(parent.dead.is_set())
                parent.abort()
                driver._retire(parent)
                with closing(driver.prepare(identity, encode(question))) as current:
                    self.assertEqual(driver.capacity.snapshot().in_use, 1)
                    self.assertFalse(current.actor.fork_borrowed_slot)

    def test_new_question_preserves_active_old_claim_and_lookup(self):
        """新问题准入保留原组正在认领的句柄及lookup保护。@return 无。"""
        for native in (False, True):
            with self.subTest(native=native), closing(self.fixture._driver(4)) as driver:
                driver.managed_oauth = driver.direct_mode = True
                identity, body = self._request(native)
                call = self._call('active-claim')
                parent = self.fixture._offered(driver.prepare(identity, encode(body)), call)
                follow = self._follow(body, call)
                with closing(driver.prepare({**identity, 'continuation_only': True}, encode(follow))) as original:
                    parent.receipt_lookups += 1
                    with closing(driver.prepare(identity, encode(self._question(follow)))):
                        self.assertIs(parent.claim, original)
                        self.assertFalse(parent.dead.is_set())
                        self.assertEqual(parent.receipt_lookups, 1)
                    parent.receipt_lookups -= 1
