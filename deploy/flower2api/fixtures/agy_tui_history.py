"""隔离回环的调用方工具夹具，保留原版 PTY 与监督器状态。"""
import json
from pathlib import Path
from time import monotonic
from uuid import uuid4

from agy_runtime.contract import InputError


def install(conversation):
    """在真实文本投递的工具边界发出合成工具。@param conversation 原版会话。@return 测试会话。"""

    class Fixture(conversation):
        """合成 MCP 调用和送达事件，文字和历史导入沿原版进程。"""

        def ask(self, prompt, until, cancelled, **options):
            """保留真实提示和答复，按标记附上调用。@param prompt 合成问题。
            @param until 本轮期限。@param cancelled 取消信号。@param options 原生选项。@return 原生答复。
            """
            answer = super().ask(prompt, until, cancelled, **options)
            if prompt.startswith('AGY_SEARCH_TOOL '):
                name, arguments = 'WebSearch', {'query': prompt.removeprefix('AGY_SEARCH_TOOL ')}
            elif prompt.startswith('AGY_HISTORY_TOOL'):
                # 单名额的 Agent 批次能走现有自动停放，后续 Read 单独走热回填。
                name, arguments = ('Agent', {'prompt': '合成派工'}) if prompt.endswith('初始工具') else (
                    'Read', {'file_path': '/fixture/agy-history.txt'})
            else:
                return answer
            self.fixture_answer = answer
            self.fixture_pid = self.terminal.process.pid
            self.fixture_call = {'id': 'call_' + uuid4().hex, 'name': name, 'args': arguments}
            return {**answer, 'calls': [self.fixture_call]}

        def resume_tools(self, results, until, cancelled, *, on_delivered, **options):
            """记录夹具工具唯一送达。@param results 新工具结果。@param until 本轮期限。
            @param cancelled 取消信号。@param on_delivered 送达回调。@param options 原生选项。@return 合成续答。
            """
            if not hasattr(self, 'fixture_call'):
                return super().resume_tools(results, until, cancelled, on_delivered=on_delivered, **options)
            assert not cancelled.is_set()
            assert [result['id'] for result in results] == [self.fixture_call['id']]
            with Path('/state/history-tool-deliveries.jsonl').open('a') as stream:
                print(json.dumps([result['id'] for result in results]), file=stream)
            for result in results:
                if 'user_followup' in result:
                    assert self.alive() and self.terminal.process.pid == self.fixture_pid
                    event = {'id': result['id'], 'text': result['user_followup']}
                    with Path('/state/history-tool-followups.jsonl').open('a') as stream:
                        print(json.dumps(event), file=stream)
            on_delivered()
            marker = json.dumps(results, ensure_ascii=False)
            if 'AGY_HISTORY_HOT_FAILURE' in marker or 'AGY_HISTORY_HOT_CUTOVER' in marker:
                project = options.get('project')
                if project:
                    project(self.fixture_answer['session'], self.fixture_answer['worker_id'], '热续轮合成片段')
                if 'AGY_HISTORY_HOT_CUTOVER' in marker:
                    assert cancelled.wait(max(0, until - monotonic()))
                    raise InputError('request_cancelled')
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_binding')
            return self.fixture_answer

    return Fixture
