"""验证请求详情四分区、阶段证据和窄屏布局（第二版靠右抽屉，旧原型比对已移除）。"""
import asyncio,json
from urllib.parse import parse_qs, urlsplit
from playwright.async_api import async_playwright,expect
from verify_environment_ui import ROOT,BASE
from verify_native_diagnostics_cpu import DiagnosticsCpuFixture,REQUEST


async def verify_tui_stages(page, dialog):
    """验证 V2 详情按来源展示已观测正文和 TLS 缺口。
    @param page 隔离浏览器页。@param dialog 请求详情。@return 无。
    """
    detail = BASE + '/admin/request-diagnostics/' + REQUEST
    attempt = '44444444-4444-4444-8444-444444444444'
    row = {'request_id': REQUEST, 'account_id': 1, 'attempt_count': 1, 'outcome': 'success', 'log_mode': 'debug'}
    observed = {'attempt_id': attempt, 'account_id': 1, 'ordinal': 1, 'status_code': 200,
                'outcome': 'success', 'context': {'kernel': 'tui_v2'}, 'capture_status': 'queued', 'log_mode': 'debug'}
    preview = {'headers': [], 'body_truncated': False, 'headers_truncated': False,
               'original_body_bytes': None, 'original_body_sha256': None}
    missing = '独立提供方的对外 TLS 写出尚未观测'
    snapshot = {**preview, 'stage': 'tui_provider_request', 'body': '{"model":"test"}', 'headers': [['Accept','text/event-stream']],
                'ingress': {**preview, 'headers': [['X-Trace','fixture']], 'body': '{"metadata":{"audit_label":"test"}}'},
                'stages': [{'stage':'ingress', 'status':'complete', 'source':'gateway_http_ingress', 'representation':'http_logical_bytes'},
                           {'stage':'tui_provider_request', 'status':'complete', 'source':'tui_sender_http', 'representation':'http_request_to_local_provider'},
                           {'stage':'wire_final', 'status':'unavailable', 'source':'unavailable', 'representation':'unavailable', 'note':missing}]}
    await page.route(detail, lambda route: route.fulfill(json={'request':row, 'attempts':[observed]}))
    await page.route(detail+'/captures/'+attempt, lambda route: route.fulfill(json={'state':'saved', 'snapshot':snapshot}))
    await page.get_by_role('button', name='详情', exact=True).first.click()
    await dialog.get_by_role('button', name='阶段证据', exact=True).click()
    stages = dialog.locator('[data-native-stages]')
    await expect(stages.get_by_role('button', name='模型请求提交')).to_have_attribute('aria-pressed', 'true')
    await expect(stages.get_by_role('columnheader', name='最终 TLS', exact=True)).to_be_visible()
    await expect(stages.get_by_role('row').filter(has_text='accept').first).to_contain_text('未知')
    await expect(stages.get_by_role('row').filter(has_text='x-trace')).to_contain_text('逐字段处理原因未记录')
    await expect(stages.locator('pre').last).to_contain_text('"model"')
    await stages.get_by_role('button', name='入口原文').click()
    await expect(stages.locator('pre').last).to_contain_text('audit_label')
    await stages.get_by_role('button', name='最终TLS写出').click()
    await expect(stages.locator('.request-empty-capture')).to_contain_text('最终 TLS 写出未采集')
    await expect(stages.locator('pre')).to_have_count(0)
    for representation, target, label, note in (
        ('request_to_account_sender', None, '提交给账号发送器', '当前发送器未采集最终 TLS 写出。'),
        ('http_request_written_to_loopback_provider', None, '提交给本地提供方', missing),
        ('http_request_to_local_provider', 'request_to_account_sender', '提交给账号发送器', '本次只保存提交阶段。'),
        ('http_request_to_local_provider', 'http_request_written_to_loopback_provider', '提交给本地提供方', missing),
    ):
        snapshot['stages'][1]['representation'] = representation
        if target:
            snapshot['stages'][1]['submission_format'] = target
        snapshot['stages'][2]['note'] = note
        await dialog.get_by_role('button', name='刷新阶段证据').click()
        await expect(stages.get_by_role('button', name=label)).to_be_visible()
        await stages.get_by_role('button', name='最终TLS写出').click()
        await expect(stages.locator('.request-empty-capture')).to_contain_text(note)
        await expect(stages.locator('.request-stages article').filter(has_text='最终TLS写出').locator('strong')).to_have_text('未采集')

    snapshot['header_policy'] = {
        'source': 'native_header_policy', 'status': 'complete', 'observed_count': 2, 'stored_count': 2,
        'decisions': [{'name': 'accept', 'action': 'runtime', 'reason': '由账号发送器生成'},
                      {'name': 'x-trace', 'action': 'drop', 'reason': '网关未转交该头'}],
    }
    snapshot['wire_final'] = {**preview, 'headers': [['Host', 'fixture.test']], 'body': '{}',
                              'complete': True, 'status': 'complete', 'source': 'tui_sender_tls'}
    snapshot['stages'][2].update(status='complete', source='tui_sender_tls',
                                 representation='http_entity_from_tls_accepted_write', note='已观测本地写出')
    snapshot['ingress']['headers_truncated'] = True
    await dialog.get_by_role('button', name='刷新阶段证据').click()
    await expect(stages.locator('.request-header-runtime')).to_contain_text('由账号发送器生成')
    await expect(stages.locator('.request-stages article').filter(has_text='最终TLS写出').locator('strong')).to_have_text('完整')
    host = stages.get_by_role('row').filter(has=page.get_by_text('host', exact=True))
    await expect(host).to_contain_text('未知')
    await expect(host).to_contain_text('已记录')
    for width in (1440, 720, 390):
        await page.set_viewport_size({'width': width, 'height': 1000})
        assert await dialog.evaluate('e => e.scrollWidth <= e.clientWidth')
        await expect(stages.get_by_role('columnheader', name='最终 TLS')).to_be_visible()
    await stages.get_by_role('combobox', name='筛选头部处理动作').click()
    await page.get_by_role('option', name='只看删除', exact=True).click()
    await expect(stages.locator('.request-evidence-table tbody tr')).to_have_count(1)
    await expect(stages.locator('.request-header-drop')).to_contain_text('x-trace')

    # 新 V2 只有入口和网关决策。重新打开以验证该尝试的默认页签。
    await page.keyboard.press('Escape')
    snapshot.update(stage='tui_ingress', headers=[], body='')
    snapshot['header_policy']['source'] = 'gateway_header_policy'
    del snapshot['wire_final']
    snapshot['stages'][1] = {'stage': 'header_policy', 'status': 'complete',
                             'source': 'gateway_header_policy', 'representation': 'json'}
    snapshot['stages'][2].update(status='unsupported', source='unavailable', representation='unavailable', note='当前 V2 内核不支持最终 TLS 写出采集。')
    await page.get_by_role('button', name='详情', exact=True).first.click()
    await dialog.get_by_role('button', name='阶段证据', exact=True).click()
    await expect(stages.get_by_role('button', name='入口原文')).to_have_attribute('aria-pressed', 'true')
    await expect(stages.locator('.request-header-summary')).to_contain_text('保存 2 / 实际 2 项')
    await expect(stages.get_by_role('columnheader')).to_have_text(['字段', '动作', '原因'])
    await stages.get_by_role('combobox', name='筛选头部处理动作').click()
    await page.get_by_role('option', name='只看删除', exact=True).click()
    await expect(stages.locator('.request-evidence-table tbody tr')).to_have_count(1)
    await expect(stages.locator('.request-header-drop')).to_contain_text('网关未转交该头')
    await stages.get_by_role('button', name='最终TLS写出').click()
    await expect(stages.locator('.request-empty-capture strong')).to_have_text('不支持')
    await expect(stages.locator('pre')).to_have_count(0)

    # AGY V2 原有入口文件可在详情同时呈现网关逐字段决策。
    await page.keyboard.press('Escape')
    observed.update(context={'kernel': 'agy_tui', 'platform': 'antigravity'}, profile_selection='agy_native')
    snapshot.update(stage='agy_ingress', stages=snapshot['stages'][:2])
    await page.get_by_role('button', name='详情', exact=True).first.click()
    await dialog.get_by_role('button', name='阶段证据', exact=True).click()
    await expect(stages.get_by_role('heading', name='头部处理', exact=True)).to_be_visible()
    await expect(stages.get_by_role('columnheader')).to_have_text(['字段', '动作', '原因'])
    await expect(stages.locator('.request-header-drop')).to_contain_text('x-trace')
    await expect(stages.locator('pre').last).to_contain_text('audit_label')


async def verify_agy_completion(page, dialog):
    """核对已完成与真实中断的筛选、颜色及停止原因。@param page 浏览器页。@param dialog 请求详情。@return 无。"""
    endpoint = BASE + '/admin/request-diagnostics'
    completed = {'request_id': REQUEST, 'status_code': 200, 'outcome': 'completed', 'attempt_count': 1}
    interrupted = dict(completed, request_id='55555555-5555-4555-8555-555555555555', outcome='incomplete')
    attempt = {'attempt_id': '44444444-4444-4444-8444-444444444444', 'ordinal': 1,
               'outcome': 'completed', 'status_code': 200, 'context': {'kernel': 'agy_tui'}}

    async def list_rows(route):
        """使用请求携带的结果条件返回合成记录。@param route 浏览器请求。@return 无。"""
        outcome = parse_qs(urlsplit(route.request.url).query).get('outcome', [''])[0]
        rows = [row for row in (completed, interrupted) if not outcome or row['outcome'] == outcome]
        await route.fulfill(json={'items': rows, 'total': len(rows), 'health': {}})

    await page.route(endpoint + '?*', list_rows)
    await page.route(endpoint + '/' + REQUEST, lambda route: route.fulfill(json={'request': completed, 'attempts': [attempt]}))
    await page.goto(BASE + '/requests')
    results = page.locator('.request-result-button')
    await expect(results.locator('.fui-badge-success')).to_have_text('已完成')
    await expect(results.locator('.fui-badge-destructive')).to_have_text('未完整结束')
    await results.filter(has_text='已完成').click()
    for tab in ('概览', '请求链路'):
        await dialog.get_by_role('tab', name=tab, exact=True).click()
        await expect(dialog.locator('dt').filter(has_text='模型停止原因').locator('+ dd')).to_have_text('未上报')
        await expect(dialog.locator('.request-detail-outcome .fui-badge-success')).to_have_text('已完成')
    await page.keyboard.press('Escape')
    await page.get_by_role('button', name='筛选', exact=True).click()
    await page.get_by_role('combobox', name='具体结果').click()
    await page.get_by_role('option', name='已完成', exact=True).click()
    await page.get_by_role('button', name='查询', exact=True).click()
    await expect(results).to_have_count(1)
    await expect(results).to_contain_text('已完成')


async def verify_agy_timeout(page, dialog):
    """验证超时后详情能按原尝试读取补写的原生证据。@param page 隔离浏览器页。@param dialog 请求详情。@return 无。"""
    endpoint = BASE + '/admin/request-diagnostics'
    request_id = '66666666-6666-4666-8666-666666666666'
    request = {'request_id': request_id, 'status_code': 503, 'outcome': 'transport_error',
               'error_stage': 'first_output_timeout', 'attempt_count': 1}
    attempt = {'attempt_id': '77777777-7777-4777-8777-777777777777', 'ordinal': 1,
               'outcome': 'transport_error', 'status_code': 200, 'error_stage': 'first_output_timeout',
               'context': {'kernel': 'agy_tui', 'kernel_version': '1.5.20', 'agy_tui_timing': {'prompt_write_ms': 12}}}
    await page.route(endpoint + '?*', lambda route: route.fulfill(json={'items': [request], 'total': 1, 'health': {}}))
    await page.route(endpoint + '/' + request_id,
                     lambda route: route.fulfill(json={'request': request, 'attempts': [attempt]}))
    await page.goto(BASE + '/requests')
    open_detail = page.get_by_role('button', name='详情', exact=True)
    await open_detail.click()
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.locator('[data-agy-tui-stage]')).to_have_text('开始写入 CLI 提示')
    await expect(dialog.locator('[data-agy-tui-error]')).to_have_count(0)
    await expect(dialog.get_by_text('清理前终端待取输入', exact=True)).to_have_count(0)
    # 旧内核未报告阈值时不显示该项。
    await expect(dialog.locator('[data-agy-auto-compact]')).to_have_count(0)
    await expect(dialog.locator('[data-agy-client-extensions]')).to_have_count(0)
    await expect(dialog.locator('[data-agy-system-source]')).to_have_count(0)
    await expect(dialog.get_by_text('历史导入', exact=True)).to_have_count(0)
    await expect(dialog.get_by_text('只读快照', exact=True)).to_have_count(0)
    await page.keyboard.press('Escape')
    attempt['context']['agy_tui_diagnostic'] = {
        'prompt_written_ms': 0, 'pty_output_after_write_ms': 17,
        'pty_pending_input_bytes': 0, 'cli_process_state': 'T'}
    policy = {'enabled': False, 'rule_version': 'fixture', 'client_extensions_configured': True,
              'client_extensions_present': True}
    attempt['context']['system_prompt_policy'] = policy
    await open_detail.click()
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.locator('[data-agy-system-source]')).to_have_text('来源未观测')
    await expect(dialog.locator('[data-agy-client-extensions]')).to_have_text('账号已选择保留 · 网关已组装用户提醒')
    await expect(dialog.locator('[data-agy-tui-stage]')).to_have_text('写入后读到终端字节')
    await expect(dialog.get_by_text('写入后首次读到终端字节', exact=True).locator('+ dd')).to_have_text('17 ms')
    await expect(dialog.get_by_text('清理前终端待取输入', exact=True).locator('+ dd')).to_have_text('0 字节')
    await expect(dialog.get_by_text('清理前 CLI 进程状态', exact=True).locator('+ dd')).to_have_text('已暂停')
    await page.keyboard.press('Escape')
    request['context'] = {'agy_session_source': 'x-session-id'}
    policy.update(source='cortex_native_default', client_extension_checkpoint=True)
    attempt['context']['agy_tui_diagnostic'].update(auto_compact_override='800K', compact_restart=True,
        shadow_fork='tail', shadow_clone_ms=0)
    await open_detail.click()
    await expect(dialog.get_by_text('会话标识来源', exact=True).locator('+ dd')).to_have_text('x-session-id')
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.locator('[data-agy-auto-compact]')).to_have_text('800K · 阈值变化后已换进程接续')
    await expect(dialog.locator('[data-agy-system-source]')).to_have_text('AGY 原生系统提示词')
    await expect(dialog.locator('[data-agy-client-extensions]')).to_contain_text('内核已登记压缩恢复')
    await expect(dialog.get_by_text('只读快照', exact=True).locator('+ dd')).to_have_text('尾部匹配 · 0 ms')
    await page.keyboard.press('Escape')
    # 快照复制回退时以回退证据为准，不能把候选匹配误报为已复用。
    request['context'] = {'agy_session_source': 'derived'}
    policy.update(client_extensions_present=False, client_extension_checkpoint=None)
    attempt['context']['agy_tui_diagnostic'].update(auto_compact_override='', compact_restart=None,
        shadow_fork_fallback='db_changed', history_seed_ms=0, history_seed_reason='auxiliary')
    await open_detail.click()
    await expect(dialog.get_by_text('会话标识来源', exact=True).locator('+ dd')).to_have_text('网关派生')
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.locator('[data-agy-auto-compact]')).to_have_text('AGY 默认')
    await expect(dialog.locator('[data-agy-client-extensions]')).to_have_text('账号已选择保留 · 本次无消息级扩展')
    await expect(dialog.get_by_text('只读快照回退', exact=True).locator('+ dd')).to_have_text('源数据已变化')
    await expect(dialog.get_by_text('只读快照', exact=True)).to_have_count(0)
    await expect(dialog.get_by_text('历史导入', exact=True).locator('+ dd')).to_have_text('辅助请求 · 0 ms')
    await page.keyboard.press('Escape')
    attempt['context']['agy_tui_diagnostic'] = {'tool_park_reason': 'hot_wait', 'checkpoint_step': 0,
                                               'checkpoint_resume': 'upgrade_tool'}
    policy.update(client_extensions_configured=False, client_extensions_present=True)
    await open_detail.click()
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.get_by_text('工具停放', exact=True).locator('+ dd')).to_have_text('热等待到期')
    await expect(dialog.get_by_text('原生检查点恢复', exact=True).locator('+ dd')).to_have_text('升级后接续已停放工具')
    await expect(dialog.locator('[data-agy-client-extensions]')).to_have_text('本轮沿用先前策略 · 网关已组装用户提醒')
    await expect(dialog.get_by_text('本轮观测到的压缩步骤', exact=True).locator('+ dd')).to_have_text('0')
    assert await dialog.evaluate('e=>e.scrollWidth<=e.clientWidth')
    await page.keyboard.press('Escape')
    attempt['context']['agy_tui_diagnostic'] = {
        'prompt_written_ms': 0, 'cli_input_ms': 42, 'error_code': 'oauth_token_expired'}
    await open_detail.click()
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.locator('[data-agy-tui-stage]')).to_have_text('CLI 已确认本轮输入')
    await expect(dialog.locator('[data-agy-tui-error]')).to_have_text('原厂 CLI 的 OAuth 令牌已过期')
    await expect(dialog.get_by_text('原生侧写完提示', exact=True).locator('+ dd')).to_have_text('0 ms')
    await expect(dialog.get_by_text('上游 HTTP 状态', exact=True).locator('+ dd')).to_have_text('未观测')
    await expect(dialog.get_by_text('模型出站', exact=True).locator('+ dd')).to_have_text('未观测')
    await expect(dialog.get_by_text('上游首包耗时', exact=True).locator('+ dd')).to_have_text('未观测')
    await page.keyboard.press('Escape')
    attempt['context']['agy_tui_diagnostic'].update(error_code='provider_rate_limit', provider_http_status=429)
    await open_detail.click()
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.locator('[data-agy-tui-stage]')).to_have_text('已观测到上游 HTTP 响应')
    await expect(dialog.get_by_text('模型出站', exact=True).locator('+ dd')).to_have_text('已取得上游回执')
    await expect(dialog.get_by_text('上游 HTTP 状态', exact=True).locator('+ dd')).to_have_text('429')
    await expect(dialog.get_by_text('上游首包耗时', exact=True).locator('+ dd')).to_have_text('未观测')
    await page.keyboard.press('Escape')
    attempt['context']['agy_tui_timing']['late_output_ms'] = 120006
    await open_detail.click()
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.locator('[data-agy-tui-stage]')).to_have_text('超时后收到有效输出')
    await expect(dialog.get_by_text('首帧进入公开响应', exact=True).locator('+ dd')).to_have_text('未观测')
    await page.keyboard.press('Escape')
    verify_url = 'https://accounts.google.com/v3/signin/continue?plt=TEST_VERIFY_TOKEN&sarp=1'
    cli_log = f'E1210 02:44:25.059877 470 input_loop.go:1247] SendUserMessage failed: Eligibility check failed: Verify your account to continue.\n\n{verify_url}'
    attempt['context']['agy_tui_diagnostic'] = {
        'prompt_written_ms': 2880, 'error_code': 'account_verification_required',
        'validation_url': verify_url, 'cli_error_log': cli_log}
    await open_detail.click()
    await expect(dialog.locator('[data-agy-overview-error]')).to_contain_text('账号需完成 Google 验证')
    await expect(dialog.locator('[data-agy-overview-cli-log]')).to_contain_text('SendUserMessage failed:')
    await expect(dialog.locator('[data-agy-overview-error] a')).to_have_attribute('href', verify_url)
    await dialog.get_by_role('tab', name='请求链路', exact=True).click()
    await expect(dialog.locator('[data-agy-tui-error]')).to_have_text('账号需完成 Google 验证')
    await expect(dialog.locator('[data-agy-validation-url] a')).to_have_attribute('href', verify_url)
    await expect(dialog.locator('[data-agy-cli-error-log]')).to_contain_text('SendUserMessage failed:')


async def main():
    """核对真实组件及字体尺寸，所有请求使用合成证据。@return 无。"""
    fixture=DiagnosticsCpuFixture(ROOT/'apps/web/dist');errors=[];out=ROOT/'.deploy/frontend-sidebar-refresh/request-deep';out.mkdir(parents=True,exist_ok=True)
    async with async_playwright() as p:
        browser=await p.chromium.launch();context=await browser.new_context(viewport={'width':1440,'height':1000});await context.route('**/*',fixture.route);await context.add_init_script("localStorage.setItem('claude-code-gateway_auth','synthetic-only')");page=await context.new_page();page.on('pageerror',lambda e:errors.append(e.stack));await page.goto(BASE+'/requests');await page.get_by_role('button',name='详情',exact=True).click();dialog=page.locator('.request-workspace');await expect(dialog.locator('.request-attempt-summary')).to_have_count(2)
        # 第二版：详情为靠右抽屉（ModalDialog placement=side），外框由 verify_ui_kit.py 对设计稿核对、各页签由 verify_records_pages_design.py 截图目视；旧原型逐项比对已移除。
        await page.evaluate('document.fonts.ready');await page.screenshot(animations='disabled',path=str(out/'overview-1440.png'))
        await dialog.get_by_role('button',name='查看链路',exact=True).first.click();await expect(dialog.locator('.request-chain-card')).to_have_count(2);await expect(dialog.get_by_role('tab',name='请求链路')).to_have_attribute('aria-selected','true')
        await dialog.get_by_role('tab',name='性能',exact=True).click();await expect(dialog.locator('.request-performance-card')).to_have_count(2);await page.screenshot(animations='disabled',path=str(out/'performance-1440.png'))
        await dialog.get_by_role('tab',name='概览',exact=True).click();await dialog.get_by_role('button',name='阶段证据',exact=True).first.click();stages=dialog.locator('[data-native-stages]');await expect(stages.locator('.request-stages article')).to_have_count(4);await expect(stages.locator('.request-header-drop')).to_contain_text('x-unregistered');await expect(stages.locator('.request-header-runtime')).to_contain_text('authorization')
        await stages.get_by_role('combobox',name='筛选头部处理动作').click();await page.get_by_role('option',name='只看删除',exact=True).click();await expect(stages.locator('.request-evidence-table tbody tr')).to_have_count(1);await stages.get_by_role('button',name='入口原文',exact=True).click();await expect(stages.locator('.request-code-block pre').last).to_contain_text('[REDACTED]');assert await page.evaluate('window.stageInjected===undefined')
        for width in [1440,720,390]:
            await page.set_viewport_size({'width':width,'height':1000});assert await dialog.evaluate('e=>e.scrollWidth<=e.clientWidth');assert await page.locator('html').evaluate('e=>e.scrollWidth<=innerWidth');await page.screenshot(animations='disabled',path=str(out/f'raw-{width}.png'))
        await dialog.get_by_role('combobox',name='当前尝试',exact=True).click();await page.get_by_role('option',name='尝试 2',exact=False).click();await dialog.get_by_role('button',name='读取阶段证据',exact=True).click();await expect(stages.get_by_text('历史记录未保存逐字段处理明细。',exact=True)).to_be_visible();await expect(stages.get_by_text('本次未采集独立最终TLS写出',exact=True)).to_be_visible()
        await page.keyboard.press('Escape')
        await expect(dialog).to_have_count(0)
        await verify_tui_stages(page, dialog)
        await page.keyboard.press('Escape')
        await expect(dialog).to_have_count(0)
        await verify_agy_completion(page, dialog)
        await verify_agy_timeout(page, dialog)
        assert not errors, errors
        assert not fixture.unexpected, fixture.unexpected
        print(json.dumps({'status': 'passed', 'screens': [1440, 720, 390],
                          'flows': ['概览与链路', '性能', '采集与动作筛选', '原文阶段', '历史缺失',
                                    'V2 提供方请求与 TLS 缺口', 'AGY 完成与中断', 'AGY 超时诊断补写', 'HTML转义', '关闭']}, ensure_ascii=False))
        await browser.close()


if __name__=='__main__':asyncio.run(main())
