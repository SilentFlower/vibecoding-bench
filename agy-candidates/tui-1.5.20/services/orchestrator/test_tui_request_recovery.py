"""用可推进的终端和合成账号回放同一轮的凭据恢复、附件停滞和提交。"""

import os
import tempfile
import time
from base64 import b64decode
from copy import deepcopy
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_auth import AgyAuthManager
from agy_runtime import interactive, tui_history, tui_supervisor
from agy_runtime.contract import InputError
from agy_runtime.credentials import read_access_document

PNG = {'mimeType': 'image/png', 'data': 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='}
GIF = {'mimeType': 'image/gif', 'data': 'R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=='}
QUESTION = {'role': 'user', 'parts': [{'text': '核对顺序'}, {'inlineData': PNG}, {'inlineData': GIF}]}
ANSWER = {'role': 'model', 'parts': [{'text': '收到'}]}
EDITOR = ['─' * 24, '>', '─' * 24, '? for shortcuts']


class Editor:
    """独立模拟每个原厂进程，记录所收附件字节，按测试时钟推进回显。"""

    def __init__(self, clock, received, stall_at=None):
        """设置停滞点。@param clock 模拟时间。@param received 收件记录。@param stall_at 停滞序号。@return 无。"""
        self.clock = clock
        self.received = received
        self.stall_at = stall_at
        self.pending = bytearray()
        self.files = []
        self.rows = ['', *EDITOR]
        self.projection = SimpleNamespace(_visible_rows=lambda: self.rows)
        self.process = Mock()
        self.process.poll.return_value = None
        self.redraws = 0
        self.recent = interactive.READY
        self.noise = False
        self.observe_input_stall = Mock()

    def advance(self, until, cancelled):
        """模拟原厂接收文件和无关输出。@param until 截止。@param cancelled 取消通知。@return 有无输出。"""
        if cancelled.is_set():
            raise InputError('request_cancelled')
        if self.clock.now >= until:
            raise InputError('request_deadline_exceeded')
        self.clock.now += .05
        if self.pending:
            path = Path(os.fsdecode(bytes(self.pending[6:-6])))
            self.files.append(path.read_bytes())
            self.pending.clear()
            if self.stall_at != len(self.files):
                self.rows[0] = f'▸ 📎 {len(self.files)} media attached (file)'
                return True
        return self.noise

    def redraw(self):
        """记录重绘，故障期间让附件数保持不变。@return 无。"""
        self.redraws += 1

    def send(self, prompt, *, before_write, diagnostic):
        """按实际写入顺序登记业务收件。@param prompt 正文。@param before_write 提交边界。@param diagnostic 诊断。@return 无。"""
        before_write()
        self.received.append((prompt, list(self.files)))
        self.files.clear()
        self.rows[:] = ['', *EDITOR]
        diagnostic.observe('prompt_written_ms')

    def close(self):
        """标记已退出。@return 无。"""
        self.process.poll.return_value = 0


class RecoveryTests(TestCase):
    """验证真实监督器的请求归属和发送前恢复。"""

    def setUp(self):
        """准备本地账号、隔离终端和模拟时钟。@return 无。"""
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = SimpleNamespace(now=time.monotonic())
        self.received = []
        self.terminals = []
        self.stalls = []
        self.events = Queue()
        self.session = uuid4().hex * 2
        self.snapshot = dict(account_id=14, credential_generation=1, access_token='old',
                             expires_at=int(time.time() * 1000) + 600000, email='user@example.test')
        self.enterContext(patch.object(tui_history, 'time', SimpleNamespace(monotonic=lambda: self.clock.now)))
        self.enterContext(patch.object(interactive, 'Terminal', side_effect=self._terminal))
        self.enterContext(patch.object(interactive.Conversation, '_wait', self._answer))
        self.enterContext(patch.object(tui_supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}))
        self.enterContext(patch.object(tui_supervisor, 'ImagePool'))
        self.enterContext(patch.object(tui_supervisor, 'Output'))
        self.enterContext(patch.object(tui_supervisor.token_relay, 'TokenRelay', return_value=None))
        self.owner = tui_supervisor.TuiSupervisor(dict(
            account_id=14, environment_id='1' * 32, environment_generation=1,
            source_sha256=interactive.SOURCE_SHA, memory_mib=0, proxy_url='', max_workers=2,
            work_root=str(self.root / 'work'), session_root=str(self.root / 'sessions'),
            binary_path=str(self.root / 'binary')))
        self.owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
        self.owner.emit = lambda kind, req=None, **kw: self.events.put((kind, req, kw))
        self.addCleanup(self.owner.close)

    def _terminal(self, image, home, work, model, proxy, resume, compact, trust):
        os.fstat(image)
        if self.terminals:
            self.assertIsNotNone(self.terminals[-1].process.poll())
        self.assertEqual(read_access_document(home)['token']['access_token'], self.snapshot['access_token'])
        terminal = Editor(self.clock, self.received, self.stalls.pop(0) if self.stalls else None)
        terminal.resume = resume
        self.terminals.append(terminal)
        if resume:
            logs = home / interactive.TRANSCRIPT.parent / 'log'
            logs.mkdir(exist_ok=True)
            (logs / 'cli-current.log').write_text(f'Resuming conversation {resume}\n')
        return terminal

    @staticmethod
    def _answer(actor, *args, **kwargs):
        actor.resume = actor.resume or str(uuid4())
        actor.cursor += 2
        actor.prompt = None
        return dict(session=actor.resume, step=actor.cursor, user_step=actor.cursor - 1,
                    text='收到', usage={}, worker_id=actor.worker_id)

    def _request(self, contents, messages=True):
        self.clock.now = time.monotonic()
        ident = str(uuid4())
        self.owner.submit(dict(schema_version=1, type='submit', request_id=ident, api_token_id=3,
            account_id=14, environment_id='1' * 32, environment_generation=1,
            credential_snapshot=self.snapshot.copy(), deadline_unix_ms=int(time.time() * 1000) + 120000,
            model='gemini-4-hydrogen-low', native_model='MODEL_PLACEHOLDER_M527', client_session=self.session,
            messages_history=messages, body={'contents': deepcopy(contents)}))
        while True:
            kind, req, result = self.events.get(timeout=5)
            if req == ident and kind in ('job_finalized', 'rejected'):
                return kind, result

    def test_identity_then_attachment_stall_submits_once(self):
        """刷新落盘后首次身份读取失败，随后第二张图片卡住，最终只交付一次。@return 无。"""
        manager = AgyAuthManager(Mock(), self.root, self.root, 'fixture', 'bridge')
        prior = {'auth_method': 'consumer', 'token': {'access_token': 'old', 'refresh_token': 'old-rt',
                                                     'expiry': '2099-01-01T00:00:00Z'}}
        updated = deepcopy(prior)
        updated['token'].update(access_token='fresh', refresh_token='new-rt')
        manager._launch = Mock(return_value=SimpleNamespace(wait=lambda timeout: {'StatusCode': 0}))
        manager._stop = Mock()
        manager._refresh_document = Mock(return_value=updated)
        manager.verify = Mock(side_effect=[ValueError('AGY 已认证状态读取失败'),
                                           {'email_address': self.snapshot['email']}])
        operation = uuid4().hex
        result = manager.refresh(operation, 14, 1, prior, '')
        self.assertEqual(manager.recover(operation, 14, 1), result)
        manager._launch.assert_called_once()
        self.assertEqual(result['first_failure'], 'identity_check')
        self.assertEqual(result['document'], updated)
        self.assertEqual(manager.verify.call_count, 2)
        for call in manager.verify.call_args_list:
            self.assertEqual(call.args, (updated, ''))
            self.assertEqual(call.kwargs, {'identity_only': True, 'account_id': 14})
        self.snapshot.update(credential_generation=result['generation'] + 1,
                             access_token=result['document']['token']['access_token'])
        self.stalls = [2, None]
        kind, receipt = self._request([QUESTION])
        self.assertEqual((kind, receipt.get('status')), ('job_finalized', 'completed'), receipt)
        self.assertEqual(len(self.terminals), 2)
        self.assertEqual(len(self.received), 1)
        self.assertEqual(self.received[0][1], [b64decode(PNG['data']), b64decode(GIF['data'])])
        self.assertEqual(receipt['tui_diagnostic']['attachment_expected'], 2)
        self.assertEqual(receipt['tui_diagnostic']['attachment_observed'], 1)

    def test_gemini_warm_turn_and_next_text_keep_session(self):
        """热会话换图卡住后恢复同一会话，连续纯文追问可用。@return 无。"""
        start = {'role': 'user', 'parts': [{'text': '第一轮'}, {'inlineData': GIF}]}
        self.assertEqual(self._request([start], False)[1].get('status'), 'completed')
        self.terminals[0].stall_at = 1
        history = [start, ANSWER, QUESTION]
        _, response = self._request(history, False)
        self.assertEqual(response.get('status'), 'completed', response)
        self.assertTrue(self.terminals[1].resume)
        follow = {'role': 'user', 'parts': [{'text': '下一轮'}]}
        self.assertEqual(self._request([*history, ANSWER, follow], False)[1].get('status'), 'completed')
        self.assertEqual([len(images) for text, images in self.received], [1, 2, 0])

    def test_stale_previous_attachments_do_not_block_text(self):
        """上轮计数未消失时也能继续纯文追问，旧图片只交付一次。@return 无。"""
        self.assertEqual(self._request([QUESTION])[1].get('status'), 'completed')
        self.terminals[0].rows[0] = '▸ 📎 2 media attached'
        follow = {'role': 'user', 'parts': [{'text': '只问文字'}]}
        kind, result = self._request([QUESTION, ANSWER, follow])
        self.assertEqual((kind, result.get('status')), ('job_finalized', 'completed'), result)
        self.assertEqual(result['tui_diagnostic']['attachment_expected'], 0)
        self.assertEqual(result['tui_diagnostic']['attachment_observed'], 2)
        self.assertEqual([len(images) for text, images in self.received], [2, 0])

    def test_cancel_during_restart_stops_before_next_process(self):
        """用户在旧进程退出时取消，原作业立即停止并保持零投递。@return 无。"""
        self.stalls = [1]
        cancelled = Event()
        actor = interactive.Conversation(0, self.root, self.snapshot, '', 'fixture', None)
        self.addCleanup(actor.close)
        original = actor.terminal.close

        def stop():
            """模拟终端关闭期间取消。@return 无。"""
            original()
            cancelled.set()

        actor.terminal.close = stop
        with self.assertRaisesRegex(InputError, 'request_cancelled'):
            actor.ask('取消', self.clock.now + 120, cancelled, images=[PNG], restart_image=0)
        self.assertEqual(len(self.terminals), 1)
        self.assertFalse(self.received)

    def test_persistent_stall_restores_the_same_request(self):
        """持续的附件故障应在写入前结束，解除占用后同文可重试。@return 无。"""
        self.stalls = [1, 1]
        kind, receipt = self._request([QUESTION])
        self.assertEqual(kind, 'rejected')
        self.assertTrue(receipt['before_send'])
        self.assertEqual(receipt['code'], 'agy_tui_execution_failed')
        self.assertEqual(len(self.received), 0)
        self.assertEqual(len(self.terminals), 2)
        self.assertLess(sum(t.redraws for t in self.terminals), 40)
        self.assertEqual(self._request([QUESTION])[1].get('status'), 'completed')
        self.assertEqual(len(self.received), 1)

    def test_slow_progress_and_wrapped_footer(self):
        """多图总耗时超过停滞窗口时，每张有进展即可继续。@return 无。"""
        term = Editor(self.clock, self.received, stall_at=1)
        term.noise = True
        start = self.clock.now
        original = term.advance

        def advance(until, cancelled):
            """持续产生无关输出，逐张延迟确认。@param until 截止。@param cancelled 取消通知。@return 是否有输出。"""
            term.stall_at = len(term.files) + 1
            original(until, cancelled)
            n = len(term.files)
            if self.clock.now >= start + n * 5:
                term.rows[:] = [f'  ▸ 📎 {n} media attached (file)', '(ctrl+o to expand)', '',
                                *EDITOR, '换行后的快捷键']
            return True

        term.advance = advance
        tui_history.attach_images([PNG, GIF, PNG], self.root, term, start + 120, Event())
        self.assertGreater(self.clock.now - start, tui_history.ATTACHMENT_STALL_SECONDS)
        self.assertEqual(term.files, [b64decode(p['data']) for p in (PNG, GIF, PNG)])
        self.assertLess(term.redraws, 20)

    def test_noise_and_cancel_do_not_trigger_more_pastes(self):
        """无关回显不延长停滞窗口，取消仍及时生效。@return 无。"""
        term = Editor(self.clock, self.received, stall_at=1)
        term.noise = True
        deadline = self.clock.now + 120
        with self.assertRaises(tui_history.AttachmentStalled):
            tui_history.attach_images([PNG], self.root, term, deadline, Event())
        self.assertLess(self.clock.now, deadline)
        self.assertEqual(len(term.files), 1)
        cancelled = Event()
        cancelled.set()
        with self.assertRaisesRegex(InputError, 'request_cancelled'):
            tui_history.attach_images([PNG], self.root, term, deadline, cancelled)
        self.assertEqual(len(term.files), 1)

    def test_partial_attachment_line_and_unrelated_history(self):
        """附件栏的半帧不代表已清空，历史伪标记不参加计数。@return 无。"""
        term = Editor(self.clock, self.received)
        term.rows[:] = ['▸ 📎 4 media attached (file)', '前一轮的其他正文', *EDITOR]
        self.assertEqual(tui_history._attachment_count(term), 0)
        term.rows[:] = ['▸ 📎 1 med', *EDITOR]
        self.assertIsNone(tui_history._attachment_count(term))
        term.rows[:] = ['  ▾ 📎 2 media attached', '', *EDITOR, '']
        self.assertEqual(tui_history._attachment_count(term), 2)
