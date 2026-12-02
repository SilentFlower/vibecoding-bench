"""用真实网关、原版 CLI 和本地 HTTPS 服务验证启动策略读取。"""

import json
from time import monotonic
from uuid import uuid4

from verify_tui_final_tls import call


def verify_startup_policy(manage, token, received, *, account, model, policy):
    """验证团队策略、模型许可及失败恢复。

    @param manage 合成账号管理入口。@param token 合成调用令牌。
    @param received 隔离模型实际收件。@param account 合成账号 ID。
    @param model 测试模型。@param policy 隔离策略服务的状态与实收记录。
    @return 各套餐及失败场景的实际结果。
    """
    results = []
    version = policy['version']
    cases = [('team', 200, {}, 200), ('enterprise', 200, {}, 200),
             ('pro', 200, {}, 200), ('max', 200, {}, 200),
             ('team', 403, {}, 503),
             ('team', 401, {}, 503),
             ('team', 200, {'allow_web_fetch': {'allowed': False}}, 503),
             ('team', 200, {}, 200)]
    for subscription, upstream, restrictions, expected in cases:
        policy.update(status=upstream, restrictions=restrictions)
        manage('PUT', f'accounts/{account}', {'subscription_type': subscription, 'tui_cli_version': version})
        session = str(uuid4())
        headers = {'x-session-id': session, 'User-Agent': 'claude-cli/2.1.293 (external, cli)',
                   'x-app': 'cli', 'x-claude-code-session-id': session}
        body = {'model': model, 'max_tokens': 128, 'stream': False, 'tools': [],
                'system': [{'type': 'text', 'text': 'x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli;'},
                           {'type': 'text', 'text': "You are Claude Code, Anthropic's official CLI for Claude."}],
                'metadata': {'user_id': json.dumps({'session_id': session, 'account_uuid': '', 'device_id': 'a' * 64})},
                'messages': [{'role': 'user', 'content': '只回答合成启动校验。'}]}
        before, reads = len(received), len(policy['received'])
        started = monotonic()
        status, raw = call(18090, 'POST', '/v1/messages', token, body, headers)
        seconds = monotonic() - started
        result = {'subscription': subscription, 'cli_version': version, 'policy_status': upstream,
                  'restricted': bool(restrictions), 'status': status, 'seconds': round(seconds, 3),
                  'model_posts': len(received) - before, 'policy_reads': len(policy['received']) - reads}
        print(json.dumps(result, ensure_ascii=False), flush=True)
        assert status == expected, (result, raw[:600])
        assert len(received) - before == int(expected == 200), result
        assert all(item['accepted'] for item in policy['received'][reads:]), result
        if subscription in ('team', 'enterprise'):
            assert result['policy_reads'] > 0, result
        if expected != 200:
            message = json.loads(raw)['error']['message']
            assert ('组织策略' in message), (result, message)
        results.append(result)
    assert all(item['accepted'] for item in policy.get('metadata_received', [])), policy.get('metadata_received')
    return {'startup_policy': results, 'real_model_requests': 0}
