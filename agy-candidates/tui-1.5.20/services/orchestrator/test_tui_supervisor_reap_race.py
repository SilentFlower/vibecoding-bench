"""回归验证 AGY V2 监督器的代次切换回收竞态、同作用域凭据隔离与锁外并发关闭。"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier, Event, Thread
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from agy_runtime import credentials, interactive, tui_supervisor


def _assert_condition_unlocked(condition):
    """在独立线程中探测条件锁当前未被持有，用于证明关闭回调未持锁阻塞监督器。
    @param condition 监督器条件锁。
    @return 无；若在 0.5 秒内无法取锁则抛出断言失败。
    """
    acquired = Event()

    def probe():
        if condition.acquire(timeout=0.5):
            try:
                acquired.set()
            finally:
                condition.release()

    worker = Thread(target=probe, daemon=True)
    worker.start()
    worker.join(timeout=1.0)
    if not acquired.is_set():
        raise AssertionError('actor.close() 执行期间仍持有 self.condition 锁')


class TuiSupervisorReapRaceTests(TestCase):
    """围绕同作用域回收竞态、锁外收口和并发回收的确定性回归测试。"""

    def _owner(self, *, max_workers=2):
        """构造挂载真实调度线程与后台回收线程的 TuiSupervisor 实例。
        @param max_workers 允许的物理工作进程上限。
        @return 已启动回收线程且在清理阶段自动关闭的监督器实例。
        """
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tui_supervisor, 'cgroup_memory', return_value={'max_bytes': 'unlimited'}))
        self.enterContext(patch.object(tui_supervisor, 'ImagePool'))
        self.enterContext(patch.object(tui_supervisor, 'Output'))
        self.enterContext(patch.object(tui_supervisor.token_relay, 'TokenRelay', side_effect=OSError('禁用受管代理')))
        owner = tui_supervisor.TuiSupervisor(dict(
            account_id=27, environment_id='1' * 32, environment_generation=1,
            source_sha256=interactive.SOURCE_SHA, memory_mib=0, proxy_url='', max_workers=max_workers,
            work_root=str(root / 'work'), session_root=str(root / 'sessions'), binary_path=str(root / 'binary')))
        owner.pool.acquire.side_effect = lambda: os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(owner.close)
        return owner

    def _scope_for(self, owner, client_session, *, api_token_id=3):
        """按 submit() 相同算法从 client_session 派生内部检查点作用域。
        @param owner 目标监督器。
        @param client_session 64 位十六进制公开会话键。
        @param api_token_id 调用方令牌编号。
        @return 派生后的内部 scope 字符串。
        """
        identity = [owner.config['account_id'], owner.config['environment_id'],
                    owner.config['environment_generation'], api_token_id]
        return hashlib.sha256(json.dumps([*identity, client_session]).encode()).hexdigest()

    def _token_digest(self, generation, token=None):
        """计算与 submit()/search() 一致的凭据身份摘要。
        @param generation 凭据代次。
        @param token 显式令牌文本；为空时使用测试默认令牌。
        @return SHA-256 原始字节摘要。
        """
        text = token or f'synthetic-token-gen-{generation}'
        return hashlib.sha256(text.encode()).digest()

    def _submission(self, owner, contents, *, generation=1, token=None, deadline_ms=10000, **fields):
        """构造符合契约的 submit 请求体。
        @param owner 目标监督器。
        @param contents 对话内容列表。
        @param generation 凭据代次。
        @param token 访问令牌；为空时按代次生成。
        @param deadline_ms 距当前的超时毫秒数。
        @param fields 附加提交字段。
        @return 提交字典。
        """
        now = time.time_ns() // 1_000_000
        return dict(
            schema_version=1, type='submit', request_id=str(uuid4()), api_token_id=3,
            **{key: owner.config[key] for key in ('account_id', 'environment_id', 'environment_generation')},
            credential_snapshot=dict(
                account_id=27, credential_generation=generation,
                access_token=token or f'synthetic-token-gen-{generation}',
                expires_at=now + 60000, email='acct27@example.test',
            ),
            deadline_unix_ms=now + deadline_ms, model='gemini-3.8-flash-low',
            native_model='MODEL_GEMINI_3_8_FLASH', body={'contents': contents}, **fields,
        )

    def _search_submission(self, owner, *, generation=1, token=None, query='test query'):
        """构造独立搜索请求体。
        @param owner 目标监督器。
        @param generation 凭据代次。
        @param token 访问令牌；为空时按代次生成。
        @param query 搜索词。
        @return 搜索提交字典。
        """
        now = time.time_ns() // 1_000_000
        return dict(
            schema_version=1, type='search', request_id=str(uuid4()), api_token_id=3,
            **{key: owner.config[key] for key in ('account_id', 'environment_id', 'environment_generation')},
            credential_snapshot=dict(
                account_id=27, credential_generation=generation,
                access_token=token or f'synthetic-token-gen-{generation}',
                expires_at=now + 60000, email='acct27@example.test',
            ),
            deadline_unix_ms=now + 10000, model='gemini-3.8-flash-low',
            native_model='MODEL_GEMINI_3_8_FLASH', body={'previous_request_id': None, 'query': query},
        )

    def _emitted_events(self, owner):
        """收集监督器输出流记录的全部事件。
        @param owner 监督器实例。
        @return 事件字典列表。
        """
        return [call.args[0] for call in owner.output.emit.call_args_list]

    def test_gen_switch_waits_for_slow_reap_same_scope_prevents_token_collision(self):
        """同作用域旧代进程正在被 _reap() 慢速关闭时，新代请求必须等待其清理 TOKEN_PATH 后再启动，消除 502。@return 无。"""
        # max_workers=4 保证全局物理名额充足，迫使序列化完全依赖 reaping_scopes 保护。
        owner = self._owner(max_workers=4)
        client_session = 'a' * 64
        scope = self._scope_for(owner, client_session)
        old_close_entered, allow_old_close = Event(), Event()
        new_spawn_entered = Event()
        session_id = str(uuid4())
        spawned_generations = []

        class TokenPublishingActor:
            """模拟真实 Conversation：启动时调用 publish_access_document，慢关闭结束时才删除 TOKEN_PATH。"""

            compact = ''
            inherit_mcp = False

            def __init__(self, image, folder, snapshot, proxy, model, previous, **options):
                """发布真实凭据文件以复现同作用域残留凭据冲突。@return 无。"""
                self.home = Path(folder) / 'home'
                self.generation = snapshot['credential_generation']
                self.tools = options.get('tools') or []
                self.closed = False
                spawned_generations.append(self.generation)
                if self.generation == 2:
                    new_spawn_entered.set()
                # 使用真实 publish_access_document，若旧进程尚未 unlink TOKEN_PATH 将直接抛 ValueError。
                credentials.publish_access_document(self.home, snapshot)

            def ask(self, prompt, until, cancelled, **options):
                """模拟正常完成一轮对话。@return 合成回答。"""
                return {'session': session_id, 'worker_id': str(uuid4()), 'step': self.generation,
                        'text': f'gen-{self.generation}-ok', 'usage': {}}

            def alive(self):
                """返回存活状态。@return 是否未关闭。"""
                return not self.closed

            def close(self):
                """模拟旧代进程收到 SIGTERM 后慢退出，退出末尾才清理 TOKEN_PATH。@return 无。"""
                if self.closed:
                    return
                if self.generation == 1:
                    _assert_condition_unlocked(owner.condition)
                    old_close_entered.set()
                    allow_old_close.wait(5)
                self.closed = True
                (self.home / credentials.TOKEN_PATH).unlink(missing_ok=True)

        with (patch.object(interactive, 'Conversation', TokenPublishingActor),
              patch.object(interactive, 'verify_history')):
            turn1 = self._submission(
                owner, [{'role': 'user', 'parts': [{'text': '第一轮'}]}],
                generation=1, client_session=client_session, messages_history=True,
            )
            owner.submit(turn1)
            with owner.condition:
                self.assertTrue(owner.condition.wait_for(lambda: turn1['request_id'] in owner.finished, timeout=3))
                self.assertIn(scope, owner.idle)
                # 模拟其他请求先推进凭据代次，触发后台 _reap() 弹出该作用域的 gen-1 空闲进程并进入慢关闭。
                owner.credential_generation = 2
                owner.credential_identity = self._token_digest(2)
                owner.condition.notify_all()

            try:
                self.assertTrue(old_close_entered.wait(2))
                with owner.condition:
                    self.assertEqual(owner.reaping_scopes.get(scope), 1)

                turn2 = self._submission(
                    owner,
                    [
                        {'role': 'user', 'parts': [{'text': '第一轮'}]},
                        {'role': 'model', 'parts': [{'text': 'gen-1-ok'}]},
                        {'role': 'user', 'parts': [{'text': '第二轮'}]},
                    ],
                    generation=2, client_session=client_session, messages_history=True,
                )
                owner.submit(turn2)

                # 在旧进程释放 TOKEN_PATH 之前，新代次请求绝对不能提前进入 Conversation(...) 触发冲突。
                self.assertFalse(new_spawn_entered.wait(0.25))
            finally:
                allow_old_close.set()

            self.assertTrue(new_spawn_entered.wait(3))
            with owner.condition:
                self.assertTrue(owner.condition.wait_for(lambda: turn2['request_id'] in owner.finished, timeout=3))
                self.assertEqual(owner.reaping, [])
                self.assertEqual(owner.reaping_scopes, {})

        events = [e for e in self._emitted_events(owner) if e.get('request_id') == turn2['request_id']]
        finalized = [e for e in events if e.get('type') == 'job_finalized']
        rejected = [e for e in events if e.get('type') == 'rejected']
        self.assertEqual(rejected, [])
        self.assertEqual(len(finalized), 1)
        self.assertEqual(finalized[0]['status'], 'completed')
        self.assertEqual(spawned_generations, [1, 2])

    def test_reap_skips_attached_scope_during_gen_switch_history_verify(self):
        """gen 切换后 _execute() 在锁外校验历史期间，_reap() 必须跳过 self.attached 中的同作用域旧进程。@return 无。"""
        owner = self._owner(max_workers=3)
        client_session = 'b' * 64
        scope = self._scope_for(owner, client_session)
        other_scope = 'c' * 64
        verify_entered, allow_verify = Event(), Event()
        other_reaped = Event()
        session_id = str(uuid4())

        class TrackedActor:
            """记录关闭者线程并校验锁未持有及真实 TOKEN_PATH 清理顺序。"""

            compact = ''
            inherit_mcp = False

            def __init__(self, image, folder, snapshot, proxy, model, previous, **options):
                """发布凭据文件。@return 无。"""
                self.home = Path(folder) / 'home'
                self.generation = snapshot['credential_generation']
                self.tools = options.get('tools') or []
                self.closed = False
                self.closed_by_reaper = None
                credentials.publish_access_document(self.home, snapshot)

            def ask(self, prompt, until, cancelled, **options):
                """返回合成回答。@return 合成回答字典。"""
                return {'session': session_id, 'worker_id': str(uuid4()), 'step': self.generation,
                        'text': f'reply-{self.generation}', 'usage': {}}

            def alive(self):
                """返回存活状态。@return 布尔值。"""
                return not self.closed

            def close(self):
                """校验锁外关闭、记录是否被后台 reaper 抢占，并清理凭据文件。@return 无。"""
                if self.closed:
                    return
                _assert_condition_unlocked(owner.condition)
                if self.generation == 1:
                    self.closed_by_reaper = (owner.reaper.ident == tui_supervisor.threading.get_ident())
                self.closed = True
                (self.home / credentials.TOKEN_PATH).unlink(missing_ok=True)

        other_actor = SimpleNamespace(
            alive=lambda: True,
            close=lambda: (_assert_condition_unlocked(owner.condition), other_reaped.set()),
        )

        def gated_verify_history(folder, checkpoint, texts):
            verify_entered.set()
            allow_verify.wait(5)

        with patch.object(interactive, 'Conversation', TrackedActor):
            turn1 = self._submission(
                owner, [{'role': 'user', 'parts': [{'text': '历史首轮'}]}],
                generation=1, client_session=client_session, messages_history=True,
            )
            owner.submit(turn1)
            with owner.condition:
                self.assertTrue(owner.condition.wait_for(lambda: turn1['request_id'] in owner.finished, timeout=3))
                old_idle = owner.idle[scope]
                # 放入另一个未在 attached 中的旧代空闲进程作为 _reap() 已执行一轮巡检的哨兵。
                owner.idle[other_scope] = tui_supervisor.IdleConversation(
                    other_actor, owner.revision, 1, time.time_ns() // 1_000_000 + 60000, time.monotonic())

            with patch.object(interactive, 'verify_history', side_effect=gated_verify_history):
                turn2 = self._submission(
                    owner,
                    [
                        {'role': 'user', 'parts': [{'text': '历史首轮'}]},
                        {'role': 'model', 'parts': [{'text': 'reply-1'}]},
                        {'role': 'user', 'parts': [{'text': '换代续轮'}]},
                    ],
                    generation=2, client_session=client_session, messages_history=True,
                )
                owner.submit(turn2)
                try:
                    self.assertTrue(verify_entered.wait(2))
                    # 主动唤醒后台 _reap()，等待未 attached 的哨兵进程被成功回收，证明巡检已完成。
                    with owner.condition:
                        owner.condition.notify_all()
                    self.assertTrue(other_reaped.wait(2))
                    with owner.condition:
                        self.assertIn(scope, owner.attached)
                        self.assertIn(scope, owner.idle)
                        self.assertNotIn(scope, owner.reaping_scopes)
                        self.assertFalse(old_idle.actor.closed)
                finally:
                    allow_verify.set()

                with owner.condition:
                    self.assertTrue(owner.condition.wait_for(lambda: turn2['request_id'] in owner.finished, timeout=3))

        self.assertTrue(old_idle.actor.closed)
        self.assertFalse(old_idle.actor.closed_by_reaper)
        events = [e for e in self._emitted_events(owner) if e.get('request_id') == turn2['request_id']]
        finalized = [e for e in events if e.get('type') == 'job_finalized']
        self.assertEqual(len(finalized), 1)
        self.assertEqual(finalized[0]['status'], 'completed')

    def test_wait_for_reaping_scope_respects_cancel_and_deadline(self):
        """等待同作用域回收完成期间响应取消与截止超时，不出现死等。@return 无。"""
        owner = self._owner(max_workers=4)
        client_session = 'd' * 64
        scope = self._scope_for(owner, client_session)
        blocking_close = Event()
        close_entered = Event()

        def slow_close():
            close_entered.set()
            blocking_close.wait(5)

        blocker = SimpleNamespace(alive=lambda: True, close=slow_close)
        try:
            with owner.condition:
                owner.idle[scope] = tui_supervisor.IdleConversation(
                    blocker, owner.revision, owner.credential_generation, 0, time.monotonic())
                owner.condition.notify_all()
            self.assertTrue(close_entered.wait(2))
            with owner.condition:
                self.assertEqual(owner.reaping_scopes.get(scope), 1)

            # 1) 取消边界：请求因同作用域正在回收而阻塞，收到 cancel 后应迅速以 cancelled 收口。
            req_cancel = self._submission(
                owner, [{'role': 'user', 'parts': [{'text': '会被取消'}]}],
                generation=1, client_session=client_session, messages_history=True,
            )
            owner.submit(req_cancel)
            self.assertTrue(owner.cancel(req_cancel['request_id'], 3))
            with owner.condition:
                self.assertTrue(owner.condition.wait_for(lambda: req_cancel['request_id'] in owner.finished, timeout=2))
            cancel_final = [e for e in self._emitted_events(owner)
                            if e.get('request_id') == req_cancel['request_id'] and e.get('type') == 'job_finalized']
            self.assertEqual(cancel_final[0]['status'], 'cancelled')

            # 2) 超时边界：短截止时间在作用域释放前到期，应迅速以 request_deadline_exceeded 失败。
            req_timeout = self._submission(
                owner, [{'role': 'user', 'parts': [{'text': '会超时'}]}],
                generation=1, client_session=client_session, messages_history=True, deadline_ms=150,
            )
            owner.submit(req_timeout)
            with owner.condition:
                self.assertTrue(owner.condition.wait_for(lambda: req_timeout['request_id'] in owner.finished, timeout=2))
            timeout_err = [e for e in self._emitted_events(owner)
                           if e.get('request_id') == req_timeout['request_id']
                           and e.get('type') == 'native_event'
                           and e.get('event', {}).get('type') == 'error']
            self.assertEqual(timeout_err[0]['event']['code'], 'request_deadline_exceeded')
        finally:
            blocking_close.set()

    def test_all_actor_close_call_sites_release_condition_lock(self):
        """验证 _execute 退役/驱逐、_execute_search 驱逐以及 _execute finally 均在条件锁外调用 actor.close()。@return 无。"""
        future_ms = time.time_ns() // 1_000_000 + 60000

        class QuickActor:
            """用于验证锁外关闭的轻量合成会话。"""

            compact = ''
            inherit_mcp = False

            def __init__(self, *args, **kwargs):
                """初始化轻量会话。@return 无。"""
                self.tools = []
                self.closed = False

            def ask(self, *args, **kwargs):
                """立即返回合成回答。@return 合成回答字典。"""
                return {'session': str(uuid4()), 'worker_id': str(uuid4()), 'step': 1, 'text': 'ok', 'usage': {}}

            def alive(self):
                """返回存活状态。@return 是否未关闭。"""
                return not self.closed

            def close(self):
                """标记已关闭。@return 无。"""
                self.closed = True

        # 场景 A：_execute 退役同作用域不可复用的 retained 进程（原 L2338），必须在锁外关闭且期间可查询状态。
        owner_retire = self._owner(max_workers=2)
        retire_session = '0' * 64
        retire_scope = self._scope_for(owner_retire, retire_session)
        retire_entered, release_retire = Event(), Event()

        def retire_close():
            _assert_condition_unlocked(owner_retire.condition)
            retire_entered.set()
            release_retire.wait(5)

        with owner_retire.condition:
            owner_retire.credential_generation = 1
            owner_retire.credential_identity = self._token_digest(1)
            owner_retire.idle[retire_scope] = tui_supervisor.IdleConversation(
                SimpleNamespace(alive=lambda: True, close=retire_close, compact='', tools=[]),
                owner_retire.revision, 1, future_ms, time.monotonic(),
            )

        with patch.object(interactive, 'Conversation', QuickActor):
            req_retire = self._submission(
                owner_retire, [{'role': 'user', 'parts': [{'text': '换代退役旧进程'}]}],
                generation=2, client_session=retire_session, messages_history=True,
            )
            owner_retire.submit(req_retire)
            try:
                self.assertTrue(retire_entered.wait(2))
                with ThreadPoolExecutor(max_workers=1) as calls:
                    status = calls.submit(owner_retire.status).result(timeout=1)
                self.assertEqual(status['allocated_workers'], 1)
                with owner_retire.condition:
                    self.assertEqual(owner_retire.reaping_scopes.get(retire_scope), 1)
            finally:
                release_retire.set()
            with owner_retire.condition:
                self.assertTrue(owner_retire.condition.wait_for(
                    lambda: req_retire['request_id'] in owner_retire.finished, timeout=3))
                self.assertEqual(owner_retire.reaping_scopes, {})

        # 场景 B：_execute 驱逐空闲 victim（原 L2341），在锁外关闭且优先避开 self.attached 作用域。
        owner_a = self._owner(max_workers=2)
        evict_entered, release_evict = Event(), Event()
        evicted_scopes = []

        def make_idle_actor(scope_name, block_close=False):
            def do_close():
                _assert_condition_unlocked(owner_a.condition)
                evicted_scopes.append(scope_name)
                if block_close:
                    evict_entered.set()
                    release_evict.wait(5)

            return SimpleNamespace(alive=lambda: True, close=do_close, compact='', tools=[])

        attached_scope = '1' * 64
        free_scope = '2' * 64
        new_session = '3' * 64
        with owner_a.condition:
            owner_a.credential_generation = 1
            owner_a.credential_identity = self._token_digest(1)
            owner_a.attached.add(attached_scope)
            # attached_scope 更早入队，但应被保护；free_scope 应被优先驱逐。
            owner_a.idle[attached_scope] = tui_supervisor.IdleConversation(
                make_idle_actor(attached_scope), owner_a.revision, 1, future_ms, time.monotonic())
            owner_a.idle[free_scope] = tui_supervisor.IdleConversation(
                make_idle_actor(free_scope, block_close=True), owner_a.revision, 1, future_ms, time.monotonic())

        with patch.object(interactive, 'Conversation', QuickActor):
            req_a = self._submission(
                owner_a, [{'role': 'user', 'parts': [{'text': '触发驱逐'}]}],
                generation=1, client_session=new_session, messages_history=True,
            )
            owner_a.submit(req_a)
            try:
                self.assertTrue(evict_entered.wait(2))
                with ThreadPoolExecutor(max_workers=1) as calls:
                    status = calls.submit(owner_a.status).result(timeout=1)
                self.assertEqual(status['allocated_workers'], 2)
                self.assertEqual(evicted_scopes, [free_scope])
                with owner_a.condition:
                    self.assertEqual(owner_a.reaping_scopes.get(free_scope), 1)
                    self.assertIn(attached_scope, owner_a.idle)
            finally:
                release_evict.set()
            with owner_a.condition:
                self.assertTrue(owner_a.condition.wait_for(lambda: req_a['request_id'] in owner_a.finished, timeout=3))
                owner_a.attached.discard(attached_scope)
                self.assertEqual(owner_a.reaping_scopes, {})

        # 场景 C：_execute_search 驱逐空闲 victim（原 L1024）必须在锁外关闭。
        owner_b = self._owner(max_workers=1)
        search_evict_entered, release_search_evict = Event(), Event()
        victim_scope = '4' * 64

        def search_victim_close():
            _assert_condition_unlocked(owner_b.condition)
            search_evict_entered.set()
            release_search_evict.wait(5)

        with owner_b.condition:
            owner_b.credential_generation = 1
            owner_b.credential_identity = self._token_digest(1)
            owner_b.idle[victim_scope] = tui_supervisor.IdleConversation(
                SimpleNamespace(alive=lambda: True, close=search_victim_close),
                owner_b.revision, 1, future_ms, time.monotonic(),
            )

        with patch.object(tui_supervisor, 'run_search', return_value={'results': []}):
            req_search = self._search_submission(owner_b, generation=1)
            owner_b.search(req_search)
            try:
                self.assertTrue(search_evict_entered.wait(2))
                with ThreadPoolExecutor(max_workers=1) as calls:
                    status = calls.submit(owner_b.status).result(timeout=1)
                self.assertEqual(status['allocated_workers'], 1)
                with owner_b.condition:
                    self.assertEqual(owner_b.reaping_scopes.get(victim_scope), 1)
            finally:
                release_search_evict.set()
            with owner_b.condition:
                self.assertTrue(owner_b.condition.wait_for(lambda: req_search['request_id'] in owner_b.finished, timeout=3))
                self.assertEqual(owner_b.reaping_scopes, {})

        # 场景 D：_execute finally 在本轮运行期间发生换代后关闭 actor（原 L2418），必须在锁外执行且保证 finished 时已关闭。
        owner_c = self._owner(max_workers=2)
        ask_entered, allow_ask_finish = Event(), Event()
        finally_close_entered, allow_finally_close = Event(), Event()
        finally_session = '5' * 64
        finally_scope = self._scope_for(owner_c, finally_session)

        class MidTurnGenSwitchActor:
            """模拟请求执行期间发生代次推进并在 finally 触发退役的原生会话。"""

            compact = ''
            inherit_mcp = False

            def __init__(self, *args, **kwargs):
                """初始化合成会话。@return 无。"""
                self.tools = []
                self.closed = False

            def ask(self, *args, **kwargs):
                """暂停等待外部推进代次后返回成功回答。@return 合成回答字典。"""
                ask_entered.set()
                allow_ask_finish.wait(5)
                return {'session': str(uuid4()), 'worker_id': str(uuid4()), 'step': 1, 'text': 'done', 'usage': {}}

            def alive(self):
                """返回存活状态。@return 是否未关闭。"""
                return not self.closed

            def close(self):
                """校验锁外关闭并阻塞至测试放行。@return 无。"""
                _assert_condition_unlocked(owner_c.condition)
                finally_close_entered.set()
                allow_finally_close.wait(5)
                self.closed = True

        created = []

        def make_actor(*args, **kwargs):
            inst = MidTurnGenSwitchActor(*args, **kwargs)
            created.append(inst)
            return inst

        with patch.object(interactive, 'Conversation', side_effect=make_actor):
            req_c = self._submission(
                owner_c, [{'role': 'user', 'parts': [{'text': '中途换代'}]}],
                generation=1, client_session=finally_session, messages_history=True,
            )
            owner_c.submit(req_c)
            try:
                self.assertTrue(ask_entered.wait(2))
                with owner_c.condition:
                    owner_c.credential_generation = 2
                    owner_c.credential_identity = self._token_digest(2)
                allow_ask_finish.set()
                self.assertTrue(finally_close_entered.wait(2))
                with ThreadPoolExecutor(max_workers=1) as calls:
                    status = calls.submit(owner_c.status).result(timeout=1)
                self.assertEqual(status['active'], 0)
                self.assertEqual(status['allocated_workers'], 1)
                with owner_c.condition:
                    self.assertEqual(owner_c.reaping_scopes.get(finally_scope), 1)
                    self.assertNotIn(req_c['request_id'], owner_c.finished)
            finally:
                allow_ask_finish.set()
                allow_finally_close.set()
            with owner_c.condition:
                self.assertTrue(owner_c.condition.wait_for(lambda: req_c['request_id'] in owner_c.finished, timeout=3))
                self.assertEqual(owner_c.reaping_scopes, {})
        self.assertTrue(created[0].closed)

    def test_reap_closes_multiple_old_gen_workers_concurrently(self):
        """后台 _reap() 回收多个旧代进程时并发执行 close()，不串行叠加耗时且全程不持条件锁。@return 无。"""
        owner = self._owner(max_workers=4)
        worker_count = 4
        barrier = Barrier(worker_count, timeout=2.0)
        closed_scopes = []
        close_delay = 0.2

        def make_slow_actor(scope_name):
            def close():
                _assert_condition_unlocked(owner.condition)
                # 若 _reap() 串行关闭，首个进程将在 Barrier(4) 处超时抛 BrokenBarrierError。
                barrier.wait()
                time.sleep(close_delay)
                closed_scopes.append(scope_name)

            return SimpleNamespace(alive=lambda: True, close=close)

        future_ms = time.time_ns() // 1_000_000 + 60000
        start = time.monotonic()
        with owner.condition:
            owner.credential_generation = 2
            for index in range(worker_count):
                scope_name = f'{index:064x}'
                owner.idle[scope_name] = tui_supervisor.IdleConversation(
                    make_slow_actor(scope_name), owner.revision, 1, future_ms, time.monotonic())
            owner.condition.notify_all()
            self.assertTrue(owner.condition.wait_for(
                lambda: not owner.idle and not owner.reaping and not owner.reaping_scopes, timeout=3))
        elapsed = time.monotonic() - start
        self.assertEqual(len(closed_scopes), worker_count)
        # 4 个各耗时 0.2s 的关闭若串行至少需 0.8s，并发应明显低于串行累加下界。
        self.assertLess(elapsed, close_delay * (worker_count - 1))

    def test_reap_oserror_preserves_scope_and_retries_and_refcount_is_safe(self):
        """close() 抛 OSError 时保留物理名额与作用域保护待下轮重试，且同作用域计数精确递减。@return 无。"""
        owner = self._owner(max_workers=2)
        scope = 'e' * 64
        attempts = []
        first_failed = Event()

        def flaky_close():
            attempts.append(1)
            if len(attempts) == 1:
                first_failed.set()
                raise OSError('原进程仍存活')

        actor = SimpleNamespace(alive=lambda: True, close=flaky_close)
        with owner.condition:
            owner.idle[scope] = tui_supervisor.IdleConversation(
                actor, owner.revision, owner.credential_generation, 0, time.monotonic())
            owner.condition.notify_all()

        self.assertTrue(first_failed.wait(2))
        with owner.condition:
            # 等待首轮失败把 closing 复位为 False，确认名额与作用域都未被提前释放。
            self.assertTrue(owner.condition.wait_for(
                lambda: len(owner.reaping) == 1 and not owner.reaping[0].closing, timeout=2))
            self.assertEqual(owner.reaping_scopes.get(scope), 1)
            status_during_retry = owner.status()
            self.assertEqual(status_during_retry['allocated_workers'], 1)
            self.assertFalse(status_during_retry['retirable'])
            # 触发下一次后台巡检重试关闭。
            owner.condition.notify_all()
            self.assertTrue(owner.condition.wait_for(
                lambda: not owner.reaping and not owner.reaping_scopes, timeout=3))
        self.assertEqual(len(attempts), 2)

        # 验证同作用域多条目引用计数互不覆盖。
        with owner.condition:
            entry_1 = owner._begin_reap_locked(scope, SimpleNamespace(close=lambda: None))
            entry_2 = owner._begin_reap_locked(scope, SimpleNamespace(close=lambda: None))
            self.assertEqual(owner.reaping_scopes.get(scope), 2)
            owner._complete_reap_locked(entry_1)
            self.assertEqual(owner.reaping_scopes.get(scope), 1)
            owner._complete_reap_locked(entry_2)
            self.assertNotIn(scope, owner.reaping_scopes)
            self.assertEqual(owner.reaping, [])
