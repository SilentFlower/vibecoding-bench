"""在隔离 V2 账号上从实际 HTTPS 收件核对版本选择、签名修复与工具回执。"""

import json
import re
from uuid import uuid4

from verify_tui_final_tls import call, wait_for


def rejection(body):
    """根据测试历史决定模型拒绝。@param body 原版 CLI 实际提交。@return 受控错误或空。"""
    blocks = [part for row in body['messages'] for part in
              (row['content'] if isinstance(row['content'], list) else [{'text': row['content']}])]
    texts = [part.get('text') for part in blocks]
    signed = any(part.get('type') == 'thinking' for part in blocks)
    receipt = any(part.get('type') == 'tool_result' for part in blocks)
    message = "messages.1.content.0: Invalid signature in thinking block"
    if "flower-signature-policy" in texts:
        return {"type": "invalid_request_error", "message": message, "code": "content_policy"}
    if "flower-signature-wrong-type" in texts:
        return {"type": "api_error", "message": message}
    if "flower-signature-other-error" in texts:
        return {"type": "invalid_request_error", "message": "ordinary invalid parameter"}
    if ("flower-signature-no-history" in texts or "flower-signature-no-id" in texts or "flower-signature-repeat" in texts or ("flower-signature-repair" in texts and signed)
            or ("flower-signature-tool" in texts and signed and receipt)):
        return {"type": "invalid_request_error", "message": message}
    return None


def check(manage, token, account, received, model, tool, args, answer, signed, cold_sender):
    """按版本验证正常收件、错误分类及原工具 ID。
    @param manage 管理入口。@param token 测试令牌。@param account 合成账号。@param received 模型收件。
    @param model 模型名。@param tool 工具声明。@param args 工具输入。@param answer 本地工具结果。
    @param signed 旧签名块。@param cold_sender 保留私有卷重启隔离发送器。@return 每个实际请求的尝试摘要。
    """
    path = f'accounts/{account}'
    report = []
    assert manage('GET', path)['tui_cli_version'] == '2.1.293'

    def submit(text, version, code, count, *, stream=False, session=None, preceding=None, tools=None):
        rows = preceding or [{'role':'user','content':'最初问题'}, {'role':'assistant','content':[signed,
            {'type':'text','text':'已有答案'}]}, {'role':'user','content':text}]
        body = {'model':model,'stream':stream,'max_tokens':128,'thinking':{'type':'adaptive'},'messages':rows}
        if tools:
            body['tools'] = tools
        ids = []
        before = len(received)
        status, raw = call(18090, 'POST', '/v1/messages', token, body,
            {'User-Agent':'flower2api-cli-choice-test/1','x-session-id':session or str(uuid4())},
            observe_headers=lambda response: ids.append(response.getheader('x-cc2api-request-id')))
        wires = [wire for _,wire,_ in received[before:]]
        assert (status,len(wires)) == (code,count), (text,version,status,len(wires),raw[:250])
        for wire in wires:
            billing = wire['system'][0]['text']
            assert re.search(r'\bcc_version='+re.escape(version)+r'\b', billing), (text,version,billing[:70])
        def completed():
            detail = manage('GET', 'request-diagnostics/'+ids[0])
            attempts = detail['attempts']
            if detail['request'].get('finished_at') and len(attempts) == count and all(a.get('status_code') for a in attempts):
                return attempts
            return None
        attempts = wait_for(completed)
        assert len(attempts) == count and all(a['account_id'] == account for a in attempts), (text,attempts)
        assert all(a['context'].get('kernel_version') == version for a in attempts), (text, attempts)
        if count == 2:
            assert [a['status_code'] for a in attempts] == [400,code], (text, attempts)
            assert attempts[1]['retry_reason'] == 'signature_repair'
            assert attempts[0]['attempt_id'] != attempts[1]['attempt_id']
            assert any(b.get('type') == 'thinking' for row in wires[0]['messages']
                       if isinstance(row['content'],list) for b in row['content'])
            assert all(b.get('type') != 'thinking' for row in wires[1]['messages']
                       if isinstance(row['content'],list) for b in row['content'])
        report.append({'case':text,'version':version,'status':status,'model_posts':len(wires),
                       'attempts':[a['attempt_id'] for a in attempts]})
        if stream and status == 200:
            events = [json.loads(line[5:]) for line in raw.splitlines() if line.startswith(b'data:')]
            assert events[-1]['type'] == 'message_stop', (text,events[-1])
        return (None if stream else json.loads(raw)), body, wires

    for version, other in [('2.1.293','2.1.321'), ('2.1.321','2.1.293')]:
        assert manage('PUT', path, {'tui_cli_version':version})['tui_cli_version'] == version
        for text,code,count in [('repair',200,2), ('wrong-type',400,1), ('other-error',400,1), ('policy',400,1), ('repeat',400,2)]:
            submit('flower-signature-'+text,version,code,count,stream=True)
        submit('flower-signature-no-history',version,400,1,preceding=[
            {'role':'user','content':'flower-signature-no-history'}])
        submit('flower-signature-no-id',version,400,1)
        session = str(uuid4())
        first, initial, _ = submit('flower-signature-tool',version,200,1,tools=[tool],session=session)
        issued, = [b for b in first['content'] if b['type']=='tool_use']
        assert issued['input'] == args
        receipt = {'type':'tool_result','tool_use_id':issued['id'],'content':answer}
        rows = [*initial['messages'],{'role':'assistant','content':first['content']},{'role':'user','content':[receipt]}]
        assert manage('PUT',path,{'tui_cli_version':other})['tui_cli_version'] == other
        submit('flower-new-session',other,200,1)
        if version == '2.1.293':
            cold_sender()
        _, _, wires = submit('flower-tool-return',version,200,2,session=session,preceding=rows,tools=[tool])
        for wire in wires:
            returned = [b['tool_use_id'] for row in wire['messages'] if isinstance(row['content'],list)
                        for b in row['content'] if b.get('type')=='tool_result']
            assert returned == [issued['id']], returned
    return {'cli_selection':report}
