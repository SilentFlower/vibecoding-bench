"""核对 AGY 监督器回收、临时输入释放和原历史字节。"""

import base64
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
from queue import Queue
import struct
import tempfile
from threading import Condition, Event, RLock, Thread
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4
import zlib

import runtime_files

from agy_runtime import interactive, supervisor, tui_caller_tools, tui_history, tui_supervisor
from agy_runtime.storage import private_dir


class ResourceEfficiencyTests(TestCase):
    """通过真实调度线程、合成终端和旧编码参考值核对资源生命周期。"""

    def _owner(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tui_supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}))
        self.enterContext(patch.object(tui_supervisor, 'ImagePool'))
        self.enterContext(patch.object(tui_supervisor, 'Output'))
        owner = tui_supervisor.TuiSupervisor(dict(
            account_id=14, environment_id='1' * 32, environment_generation=2,
            source_sha256=interactive.SOURCE_SHA, memory_mib=0, proxy_url='', max_workers=1,
            work_root=str(root / 'work'), session_root=str(root / 'sessions'), binary_path=str(root / 'binary')))
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(owner.close)
        return owner

    def _submission(self, owner, contents, **fields):
        now = time.time_ns() // 1_000_000
        return dict(schema_version=1, type='submit', request_id=str(uuid4()), api_token_id=3,
                    **{key: owner.config[key] for key in ('account_id', 'environment_id', 'environment_generation')},
                    credential_snapshot=dict(account_id=14, credential_generation=1, access_token='synthetic',
                                             expires_at=now + 60000, email='synthetic@example.test'),
                    deadline_unix_ms=now + 10000, model='gemini-3.8-flash-low',
                    native_model='MODEL_GEMINI_3_8_FLASH', body={'contents': contents}, **fields)

    def test_history_hash_updates_match_original_bytes(self):
        """逐轮记录散列更新的输入字节，核对 Unicode、文本分片、工具结构及有限特殊数值。@return 无。"""
        contents = [{'parts': [{'text': '中文😀\x00\r'}, {'text': '\n\t"\\' * 60000},
                               {'inlineData': {'mimeType': 'image/png', 'data': 'YWJj' * 70000}}]}]
        contents.extend({'role': 'model' if index % 2 else 'user', 'parts': [
            {'text': '普通文字'}, {'text': '思考', 'thought': True},
            {'functionCall': {'id': '调用', 'args': {'a': [-0.0, 10.0, 1e-7, 1e30, 9007199254740993, None, True]}}},
            {'functionResponse': {'response': {'结果': '\r\n', 'raw': [-0.0, 1e-7, 1e30, 9007199254740993]}}}]} for index in range(257))
        sha256 = hashlib.sha256
        expected, observed = [], []
        seed = '原检查点'
        key = seed
        for turn in contents:
            parts, text = [], []
            for item in turn['parts']:
                fragment = interactive.plain_text(item)
                if fragment is not None:
                    text.append(fragment)
                else:
                    if text:
                        parts.append({'text': ''.join(text).replace('\r\n', '\n')})
                        text.clear()
                    if 'functionCall' in item:
                        item = tui_caller_tools._canonicalize_json(item)
                    parts.append(item)
            if text:
                parts.append({'text': ''.join(text).replace('\r\n', '\n')})
            raw = json.dumps([key, {'role': 'user', **turn, 'parts': parts}], sort_keys=True,
                             separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
            expected.append(raw)
            key = sha256(raw).hexdigest()

        def record():
            digest = Mock(wraps=sha256())
            observed.append(digest)
            return digest

        with patch.object(tui_supervisor.hashlib, 'sha256', side_effect=record):
            self.assertEqual(tui_supervisor._history_key(contents, seed), key)
        chunks = [[call.args[0] for call in item.update.call_args_list] for item in observed]
        self.assertEqual([b''.join(parts) for parts in chunks], expected)
        self.assertLess(max(map(len, chunks[0])), len(expected[0]))
        for value in (float('nan'), float('inf'), -float('inf')):
            with self.assertRaises(ValueError):
                tui_supervisor._digest(value)

    def test_history_pages_and_atomic_write_keep_original_bytes(self):
        """核对旧页边界、可见档案字节、旧宿主字符串协议和失败回滚。@return 无。"""
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        rows = [{'role': 'user', 'parts': [{'text': text}]} for text in ('前一轮', '中文😀' * 4000, '尾轮')]
        legacy = '\n'.join(json.dumps(row, ensure_ascii=False, separators=(',', ':'))
                           for row in tui_history._client_records(rows, [], False)).encode()
        expected = []
        start = 0
        while start < len(legacy):
            end = min(start + tui_history.PAGE_BYTES, len(legacy))
            if end < len(legacy):
                while legacy[end] & 0xc0 == 0x80:
                    end -= 1
                cut = legacy.rfind(b'\n', start, end)
                if cut > start:
                    end = cut + 1
            expected.append(legacy[start:end].decode())
            start = end
        history = tui_history.client_history(rows)
        self.assertEqual(history.pages, expected)
        history.save(folder)
        self.assertEqual(tui_history.restore(folder, history.digest()).pages, expected)

        output = tui_supervisor._save_visible_history(folder, None, rows, rows, None)
        raw = json.dumps({'parent': None, 'seed': '', 'rows': rows}, ensure_ascii=False,
                         separators=(',', ':'), allow_nan=False).encode()
        path = folder / 'visible-history' / output['digest']
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual((output['bytes'], output['digest']), (len(raw), hashlib.sha256(raw).hexdigest()))
        self.assertEqual(tui_supervisor._restore_visible_history(folder, output, output['key']), rows)

        def broken():
            yield '尚未完整的档案'
            raise ValueError('合成编码错误')

        with self.assertRaisesRegex(ValueError, '合成编码错误'):
            tui_history.write_history_parts(path, broken())
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(list(path.parent.iterdir()), [path])

        atomic_text = runtime_files.atomic_text

        def legacy_atomic(target, value, *args, **kwargs):
            self.assertIsInstance(value, str)
            return atomic_text(target, value, *args, **kwargs)

        with (patch.object(runtime_files, 'ATOMIC_TEXT_PARTS_PROTOCOL', 0),
              patch.object(runtime_files, 'atomic_text', side_effect=legacy_atomic)):
            history.save(folder)
            self.assertEqual(tui_supervisor._save_visible_history(folder, None, rows, rows, None), output)

    def test_slow_cli_close_releases_lock_and_keeps_physical_slot(self):
        """慢退出时可读取状态、提交和取消。收口前原进程仍占用其物理名额。@return 无。"""
        owner = self._owner()
        closing, release = Event(), Event()

        def close():
            closing.set()
            release.wait(5)

        actor = SimpleNamespace(close=close, alive=lambda: True)
        with owner.condition:
            owner.idle['expired'] = tui_supervisor.IdleConversation(
                actor, owner.revision, owner.credential_generation, 0, time.monotonic())
            owner.condition.notify_all()
        with ThreadPoolExecutor(max_workers=1) as calls:
            try:
                self.assertTrue(closing.wait(2))
                status = calls.submit(owner.status).result(timeout=2)
                self.assertEqual((status['idle_workers'], status['allocated_workers']), (0, 1))
                self.assertFalse(status['retirable'])
                request = self._submission(owner, [{'parts': [{'text': '新问题'}]}])
                calls.submit(owner.submit, request).result(timeout=2)
                self.assertTrue(calls.submit(owner.cancel, request['request_id'], 3).result(timeout=2))
                with owner.condition:
                    self.assertTrue(owner.condition.wait_for(lambda: request['request_id'] in owner.finished, timeout=2))
                self.assertEqual(owner.status()['active'], 0)
            finally:
                release.set()

    def test_receipt_expiration_and_capacity_guard_retirement(self):
        """未过期的轻量回执保护原进程，按过期与容量清理。@return 无。"""
        owner = self._owner()
        now = time.monotonic()
        with owner.condition:
            owner.receipts = OrderedDict((str(index), (3, 'digest', now + 60))
                                         for index in range(tui_supervisor.TOOL_RECEIPT_LIMIT + 1))
            owner.receipts['expired'] = (3, 'digest', now - 1)
            owner._prune_receipts(now)
            self.assertEqual(len(owner.receipts), tui_supervisor.TOOL_RECEIPT_LIMIT)
            self.assertNotIn('expired', owner.receipts)
            self.assertNotIn('0', owner.receipts)
            self.assertFalse(owner.status()['retirable'])
            owner._prune_receipts(now + 61)
            self.assertTrue(owner.status()['retirable'])
            owner.controls['control'] = Event()
            self.assertFalse(owner.status()['retirable'])
            del owner.controls['control']

    def test_releases_input_before_stream_and_tool_wait_then_restores_history(self):
        """带大图和冷历史的轮次及时释放正文，续轮交付原工具结果并恢复完整检查点。@return 无。"""
        owner = self._owner()
        entered, finish_generation, pending, finished = Event(), Event(), Event(), Event()
        image_buffer, received = [], []
        call = {'name': 'lookup', 'id': 'native-call', 'args': {}}
        model = {'role': 'model', 'parts': [{'text': '一条工具调用'}, {'functionCall': call}]}
        native_reply = {'session': str(uuid4()), 'worker_id': str(uuid4()), 'step': 1, 'usage': {}}

        class Actor:
            """模拟已导入历史并完成终端写入的同一个原生会话。"""

            inherit_mcp = True

            def __init__(self, *args, tools, native_history, **options):
                """记录是否已交付历史。@param args 启动参数。@param tools 调用声明。
                @param native_history 已投影的原生历史。@param options 其余启动选项。@return 无。
                """
                self.tools = tools
                self.imported = bool(native_history[0])

            def ask(self, prompt, until, cancelled, *, before_write, images, **options):
                """冻结图片引用并暂停生成。@param prompt 提示。@param until 截止。
                @param cancelled 取消事件。@param before_write 本轮提交回调。@param images 图片。
                @param options 其余生成选项。@return 工具终态。
                """
                if not self.imported or len(images) != 1:
                    raise AssertionError('冷历史或图片未交付')
                image_buffer.append(images)
                before_write()
                entered.set()
                finish_generation.wait(5)
                return {**native_reply, 'text': '一条工具调用', 'calls': [call]}

            def resume_tools(self, results, until, cancelled, *, on_delivered, **options):
                """确认原回填并返回续轮正文。@param results 已核对结果。@param until 截止。
                @param cancelled 取消事件。@param on_delivered 交付回执。@param options 其余选项。@return 最终回答。
                """
                received.extend(results)
                on_delivered()
                return {**native_reply, 'step': 3, 'text': '续轮成功'}

            def alive(self):
                """返回合成终端存活状态。@return 真。"""
                return True

            def close(self):
                """关闭合成终端。@return 无。"""

        def chunk(kind, data):
            return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

        png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
               + chunk(b'tEXt', b'comment\0' + b'x' * (512 * 1024))
               + chunk(b'IDAT', zlib.compress(b'\0\x01\x02\x03')) + chunk(b'IEND', b''))
        contents = [{'role': 'user', 'parts': [{'text': '原历史' + '字' * 80000}]},
                    {'role': 'model', 'parts': [{'text': '旧回答'}]},
                    {'role': 'user', 'parts': [{'text': '新问题'},
                     {'inlineData': {'mimeType': 'image/png', 'data': base64.b64encode(png).decode()}}]}]
        submission = self._submission(owner, contents, client_session='2' * 64, messages_history=True)
        submission['body']['tools'] = [{'functionDeclarations': [{'name': 'lookup'}]}]
        request_id = submission['request_id']
        execute = owner._execute

        def emitted(event):
            if event.get('event', {}).get('native_tool_pending'):
                pending.set()

        owner.output.emit.side_effect = emitted

        def finish(*args):
            try:
                execute(*args)
            finally:
                finished.set()

        with (patch.object(interactive, 'Conversation', Actor),
              patch.object(owner, '_execute', side_effect=finish)):
            try:
                owner.submit(submission)
                self.assertTrue(entered.wait(3))
                job = owner.jobs[request_id]
                self.assertEqual(image_buffer, [[]])
                self.assertFalse({'body', 'current_images', 'prior_history', 'native_history'} & job.value.keys())
                finish_generation.set()
                self.assertTrue(pending.wait(3))
                self.assertEqual(owner.status()['tool_waiting'], 1)
                self.assertEqual(job.value['input_prefix'], (len(contents), tui_supervisor._history_key(contents)))
                followup = [*contents, model, {'role': 'user', 'parts': [{'functionResponse': {
                    'id': call['id'], 'name': call['name'], 'response': {'ok': True}}}]}]
                done = Event()
                control = dict(request_id=str(uuid4()), previous_request_id=request_id, api_token_id=3,
                               body={'contents': followup})
                owner.finish_tools(control, done)
                self.assertTrue(done.is_set() and job.receipt is not None)
                following = self._submission(owner, followup, client_session='2' * 64, messages_history=True,
                                             previous_tool_attempt=request_id, previous_tool_revision=owner.revision)
                following['credential_snapshot'] = submission['credential_snapshot']
                owner.submit(following)
                self.assertTrue(finished.wait(3))
                self.assertEqual(received, [{'id': call['id'], 'name': call['name'], 'response': {'ok': True}}])
                self.assertEqual(job.value, {})
                self.assertIsNone(job.receipt)
                folder = owner.sessions / job.checkpoint_scope
                state = tui_supervisor.read_private(folder / 'session.json')
                history = tui_supervisor._restore_visible_history(folder, state['visible_history'], state['history_key'])
                self.assertEqual(history, [*followup, {'role': 'model', 'parts': [{'text': '续轮成功'}]}])
                owner.finish_tools(control, Event())
                self.assertEqual(owner.output.emit.call_args.args[0]['type'], 'tools_finished')
            finally:
                finish_generation.set()

    def test_v1_worker_high_rss_waits_for_idle_and_closes_outside_lock(self):
        """原工具作业和模板保留物理进程，唯一基础热进程空闲后可按 RSS 回收。@return 无。"""
        owner = supervisor.Supervisor.__new__(supervisor.Supervisor)
        owner.condition = Condition(RLock())
        owner.closed, owner.restore_allowed = False, True
        owner.credential_generation, owner.search_slots = 1, 0
        owner.config = {'max_workers': 3}
        closing, release = Event(), Event()

        def close():
            closing.set()
            release.wait(5)

        def worker(pid, busy=False, parked=False):
            return SimpleNamespace(busy=busy, parked=parked, key=(1,),
                credential_expires_at=time.time_ns() // 1_000_000 + 60000,
                last_used=time.monotonic(), running=lambda: True,
                process=SimpleNamespace(pid=pid), close=close)

        idle, waiting, template = worker(1), worker(2, busy=True), worker(3, parked=True)
        owner.workers = [idle, waiting, template]
        job_done = Event()
        owner.jobs = {'pending': {'worker': idle, 'finished': job_done}}
        sampled = Event()

        def rss(process):
            self.assertEqual(process.pid, idle.process.pid)
            sampled.set()
            return supervisor.WORKER_RSS_BUDGET + 1

        with patch.object(supervisor, '_resident_bytes', side_effect=rss):
            reaper = Thread(target=owner.reap_idle, daemon=True)
            reaper.start()
            try:
                self.assertTrue(sampled.wait(2))
                self.assertFalse(closing.wait(.05))
                job_done.set()
                with owner.condition:
                    owner.condition.notify_all()
                self.assertTrue(closing.wait(2))
                self.assertTrue(owner.condition.acquire(timeout=1))
                try:
                    owner.closed = True
                finally:
                    owner.condition.release()
            finally:
                release.set()
                reaper.join(3)
        self.assertEqual(owner.workers, [waiting, template])

    def test_v1_worker_start_disables_bytecode(self):
        """从 Worker.start 启动真实合成内核并核对模块导入产物。@return 无。"""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = private_dir(root / 'agy_runtime')
        (package / '__init__.py').touch()
        (package / 'fixture.py').write_text("identity = 'synthetic'")
        (package / 'kernel.py').write_text(
            "import json, os, sys\nfrom .fixture import identity\nassert sys.dont_write_bytecode\n"
            "print(json.dumps(dict(type='worker_ready', protocol='agy-native-stdio', schema_version=1,"
            "source_sha256=identity, native_pid=os.getpid())), flush=True)\nsys.stdin.read()\n")
        owner = SimpleNamespace(closed=False, image_sha='synthetic', socket_path=root / 'image.sock',
                                pool=SimpleNamespace(source_sha256='synthetic'))
        worker = supervisor.Worker.__new__(supervisor.Worker)
        worker.owner, worker.folder, worker.config = owner, root, {}
        worker.lifecycle_lock, worker.closed, worker.seed_template = RLock(), False, False
        worker.events, worker.event_budget, worker.event_bytes = Queue(), Condition(), 0
        worker.busy = True
        with patch.object(supervisor, '__file__', str(package / 'supervisor.py')):
            try:
                worker.start(time.monotonic() + 3)
                self.assertFalse((package / '__pycache__').exists())
            finally:
                worker.process.stdin.close()
                worker.process.wait(timeout=3)
                worker.reader.join(3)
                worker.process.stdout.close()
