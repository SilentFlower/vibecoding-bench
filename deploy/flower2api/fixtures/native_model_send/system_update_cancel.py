"""用原网关维护入口核对官方CLI续轮取消、持久消费事实及容量恢复。"""

from contextlib import closing
from http.client import HTTPConnection, IncompleteRead
import json
from pathlib import Path
from time import monotonic
from uuid import uuid4

from runtime_files import atomic_json
from verify_tui_final_tls import call, encoded, wait_for


def verify_cancel(manage, token, headers, follow, received, gate, sender_status, cutover, restart_sender,
                  restart_gateway, read_prefix, find_cli, fresh_question, *, after_tool_start):
    """取消已消费结果的实际生成，半工具组另核对双进程重启。

    @param manage 原管理员入口。@param token 原调用方。@param headers 原公开会话。
    @param follow 已实际消费的工具结果。@param received 隔离模型实收。@param gate 原私有门禁。
    @param sender_status 原发送器只读状态。@param cutover 带内部证明的原维护调用。
    @param restart_sender 原发送器重启入口。@param restart_gateway 原网关重启入口。
    @param read_prefix 原公开流读取器。@param find_cli 原CLI命令归属核对器。
    @param fresh_question 后续独立问题。@param after_tool_start 是否交付下一工具的部分参数。
    @return 原轮取消、持久防重放和新问题投递证据。
    """
    marker = ('--name=' + headers['x-session-id']).encode()
    cli, = [path for path in Path('/proc').glob('[0-9]*/cmdline') if find_cli(path, marker)]
    admission = json.loads((gate / 'admission.json').read_bytes())
    with closing(HTTPConnection('127.0.0.1', 18090, timeout=30)) as connection:
        connection.request('POST', '/v1/messages', encoded(follow), {
            'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
            'anthropic-version': '2023-06-01', **headers})
        with closing(connection.getresponse()) as response:
            assert response.status == 200
            request_id = response.getheader('x-cc2api-request-id')
            events, tool_started = [], False
            while True:
                event, = [json.loads(line[5:]) for line in read_prefix(response, 1)]
                events.append(event)
                tool_started |= event.get('content_block', {}).get('type') == 'tool_use'
                delta = event.get('delta', {})
                if (after_tool_start and tool_started and delta.get('type') == 'input_json_delta'
                        and delta.get('partial_json')):
                    assert not delta['partial_json'].endswith('}'), events
                    break
                if not after_tool_start and delta.get('type') == 'text_delta' and delta.get('text'):
                    break
                assert event['type'] != 'message_stop', ('流已完成，尚未达到取消边界', events)
            assert len(received) == 2
            admission.update(phase='blocked', operation_id=str(uuid4()), epoch=str(uuid4()),
                             target_release='system-ci-123-1', revision=str(uuid4()))
            atomic_json(gate / 'admission.json', admission)
            began = monotonic()
            status, raw = cutover({key: admission[key] for key in ('operation_id', 'epoch')} | {
                'preserve_tui': True, 'cancel_tui_inference': True})
            assert status == 200, (status, raw)
            receipt = json.loads(raw)
            assert receipt['cancel_tui_inference'] is True and receipt['preserve_tui'] is True
            try:
                tail = response.read()
            except (IncompleteRead, ConnectionError, OSError) as error:
                interrupted = type(error).__name__
            else:
                raise AssertionError(('维护取消应形成残缺响应', tail))

    def released():
        gateway, sender = manage('GET', 'runtime/system-update/status'), sender_status()
        return (gateway, sender) if (gateway['active'] == sender['active'] == 0
            and sender['tui_v2']['idle'] and not cli.parent.exists()) else None

    gateway, sender = wait_for(released)
    elapsed = monotonic() - began
    assert len(received) == 2
    atomic_json(gate / 'admission.json', {**admission, 'phase': 'idle', 'operation_id': None, 'target_release': None})
    def rejected_headers(response):
        assert response.status in (400, 409), ('已消费结果重交应在模型投递前拒绝', response.status)

    status, raw = call(18090, 'POST', '/v1/messages', token, follow, headers, observe_headers=rejected_headers)
    assert status in (400, 409) and len(received) == 2, (status, raw, len(received))
    rejected = status
    if after_tool_start:
        restart_sender()
        restart_gateway()
        status, raw = call(18090, 'POST', '/v1/messages', token, follow, headers, observe_headers=rejected_headers)
        assert status in (400, 409) and len(received) == 2, (status, raw, len(received))
    fresh = {**follow, 'stream': False, 'messages': [*follow['messages'][:-1],
        {'role': 'user', 'content': [*follow['messages'][-1]['content'], {'type': 'text', 'text': fresh_question}]}]}
    status, raw = call(18090, 'POST', '/v1/messages', token, fresh, headers)
    assert status == 200 and len(received) == 3, (status, raw, len(received))
    return {'after_tool_start': after_tool_start, 'cancel_seconds': elapsed, 'partial_frames': len(events),
        'wire_error': interrupted, 'gateway_active': gateway['active'], 'sender_active': sender['active'],
        'sender_idle': sender['tui_v2']['idle'], 'original_cli_released': True,
        'consumed_receipt_retry_status': rejected, 'sender_and_gateway_restart_checked': after_tool_start,
        'model_posts_after_cancel': 2, 'new_question_status': status, 'model_posts_after_new_question': len(received),
        'request_id': request_id, 'real_model_calls': 0}
