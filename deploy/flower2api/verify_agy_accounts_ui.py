"""使用正式前端构建验证平台、两账号策略及原生授权交互，API均为合成。"""
import asyncio
import copy
import json
import sys
import time
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import async_playwright, expect
from verify_accounts_design import AccountDesignFixture
from verify_environment_ui import BASE, ROOT
from source_layout import source_path

sys.path.insert(0, str(source_path(ROOT, 'orchestrator')))
from agy_kernel_release import PRESET_KERNELS


async def token_color(page, name):
    """读取主题 token 的实际计算色值，进度条颜色改取语义 token 后不再写死。@param page 页面。@param name token 名。@return rgb() 字符串。"""
    return await page.evaluate("n=>{const e=document.createElement('i');e.style.color=`var(${n})`;document.body.append(e);const c=getComputedStyle(e).color;e.remove();return c}", name)


class PlatformFixture(AccountDesignFixture):
    """保留原CC夹具，增加独立AGY账号与授权会话。"""

    def __init__(self):
        """创建两AGY及一CC账号。@return 无。"""
        super().__init__()
        self.accounts = [dict(copy.deepcopy(self.account_template), id=i, platform='antigravity',
            name=f'AGY账号{i}', email=f'agy{i}@example.test', agy_system_prompt_homoglyph_enabled=False,
            credential_state={'phase':'ready','generation':1}, usage_data={'platform':'antigravity',
                'capabilities':{'source':'agy:1.5.9:native','observed_at_ms':int(time.time()*1000),
                    'models':['gemini-synthetic'], 'provider':{'userTier':{'name':'合成分级'}}}}) for i in [1,2]]
        self.accounts.append(dict(copy.deepcopy(self.account_template), id=3, name='CC兼容账号', platform='claude_code'))
        self.accounts[0].update(proxy_name='当前合成线路', proxy_url='socks5h://original.example.test:1080')
        self.selected_proxy = dict(id='synthetic-route', revision='synthetic-revision',
            name='新合成线路', public_url='socks5h://candidate.example.test:1080')
        now = int(time.time() * 1000)
        self.accounts[0]['usage_data']['capabilities']['provider']['userTier'] = {'name': 'Google AI Ultra', 'id': 'g1-ultra-tier'}
        self.accounts[1]['usage_data']['capabilities']['provider']['userTier'] = 'Google AI Pro'
        self.accounts[0]['usage_data']['platform_quota'] = {
            'status': 'ok', 'plan': 'Pro', 'tier': 'Google AI Ultra', 'checked_at_ms': now,
            'groups': {'observed_at_ms': now, 'items': [{'name': 'Gemini Models', 'windows': [
                {'id': 'gemini-5h', 'period': '5h', 'remaining_fraction': 0, 'reset_at': '2099-01-01T05:00:00Z'},
                {'id': 'gemini-weekly', 'period': 'weekly', 'remaining_fraction': None, 'reset_at': None},
            ]}]},
            'models': {'observed_at_ms': now, 'items': [
                {'model': 'gemini-synthetic', 'remaining_fraction': 0.4, 'reset_at': None},
            ]},
        }
        self.accounts[0]['agy_quota_exhaustion'] = {'gemini_until': '2099-01-01T05:00:00Z'}
        self.accounts[0]['agy_request_usage'] = {
            'five_hour': {'requests': 1, 'tokens': 0, 'partial_requests': 0},
            'seven_day': {'requests': 2, 'tokens': 1200, 'partial_requests': 1},
        }
        self.accounts[0].update(current_concurrency=1, active_requests=1, rpm_current=5, queued_requests=2)
        self.oauth_sessions = {}
        self.held_generate = None
        self.kernels = {i: {'current': self.kernel_identity('1.5.9'), 'pending': None,
            'revision': None, 'error': None} for i in (1, 2)}
        self.busy_kernels = set()
        self.broken_kernels = set()

    @staticmethod
    def kernel_identity(preset):
        """生成与产品目录一致的版本身份。@param preset 当前选项。@return 生效身份。"""
        return {'kernel': PRESET_KERNELS[preset], 'preset': preset, 'source_version': preset.split('-')[0],
            'backend': 'agy_tui' if preset.endswith('-v2') else 'agy'}

    def settle_kernel(self, account):
        """释放原工作后应用已受理的选择。@param account 原账号。@return 无。"""
        self.busy_kernels.discard(account)
        state = self.kernels[account]
        state.update(current=self.kernel_identity(state['pending']), pending=None, revision=None)

    async def route(self, route):
        """模拟平台授权和取消，记录准确请求。@param route 请求。@return 无。"""
        parsed = urlsplit(route.request.url)
        path = parsed.path
        if path == '/runtime/api/environments':
            query = parse_qs(parsed.query)
            visible = set(map(int, query.get('agy_accounts', self.kernels)))
            rows = [{'environment_id': str(i)*32, 'gateway_account_id': i, 'state': 'ready', 'generation': 4,
                'agy_kernel': state} for i, state in self.kernels.items() if i in visible]
            return await self.respond(route, rows)
        if path.endswith('/agy-kernel'):
            account = int(path.split('/')[-2][0])
            state = self.kernels[account]
            if route.request.method == 'POST':
                body = route.request.post_data_json
                self.writes.append(dict(path=path, method='POST', body=body))
                assert body == {'expected_account_id': account, 'expected_generation': 4,
                    'expected_revision': state['revision'], 'expected_kernel': state['current']['kernel'],
                    'preset': body['preset']}, body
                if account in self.broken_kernels:
                    state.update(pending=None, revision='a'*32, error='账号镜像的内核归档摘要失配')
                    return await self.respond(route, {'detail': state['error']}, 409)
                if account in self.busy_kernels:
                    state.update(pending=body['preset'], revision='b'*32, error=None)
                else:
                    state.update(current=self.kernel_identity(body['preset']), pending=None, revision=None, error=None)
            return await self.respond(route, {'generation':4, 'kernel':state['current']['kernel'], 'selection':state})
        if path == '/admin/proxies':
            return await self.respond(route, {'data': [self.selected_proxy],
                'total': 1, 'page': 1, 'page_size': 20, 'total_pages': 1})
        if path == '/admin/oauth/generate-auth-url':
            body = route.request.post_data_json
            self.writes.append(dict(path=path, method='POST', body=body))
            identity = ('a' if body.get('account_id') else 'b')*32
            self.oauth_sessions[identity] = body
            if self.held_generate:
                await self.held_generate.wait()
            return await self.respond(route, {'session_id':identity,'auth_url':'https://accounts.google.com/synthetic-only'})
        if path.endswith('/cancel') and '/admin/oauth/' in path:
            self.writes.append(dict(path=path,method='POST',body={}))
            return await self.respond(route, {'phase':'cancelled'})
        if path == '/admin/oauth/exchange-code':
            body = route.request.post_data_json
            self.writes.append(dict(path=path,method='POST',body=body))
            session = self.oauth_sessions[body['session_id']]
            target = session.get('account_id')
            email = f'agy{target}@example.test' if target else 'new-agy@example.test'
            if target and session.get('proxy_id') == self.selected_proxy['id']:
                account = next(item for item in self.accounts if item['id'] == target)
                account.update(proxy_name=self.selected_proxy['name'], proxy_url=self.selected_proxy['public_url'])
            return await self.respond(route, dict(access_token='synthetic-at',refresh_token='synthetic-rt',
                expires_at=4070908800,expires_in=3600,email_address=email))
        return await super().route(route)


async def verify_kernels(page, fixture, first, second):
    """使用实际账号表单验收选项、保存载荷、失败与新会话读回。@param page 页面。@param fixture 合成接口。@param first 主账号卡。@param second 隔离卡。@return 无。"""
    dialog = page.get_by_role('dialog')
    group = dialog.get_by_role('radiogroup', name='请求内核')
    save = dialog.get_by_role('button', name='保存修改', exact=True)
    routing = first.locator('.account-routing')

    async def open_editor():
        await first.get_by_role('button', name='编辑', exact=True).click()
        await expect(group.get_by_role('radio', name='1.5.20 V1（原生）')).to_be_enabled()

    await open_editor()
    await expect(group.get_by_role('radio')).to_have_count(3)
    await expect(group.get_by_role('radio', name='1.5.9（内置默认）')).to_be_checked()
    await group.get_by_role('radio', name='1.5.20 V1（原生）').click()
    await save.click()
    await expect(dialog).to_have_count(0)
    await expect(routing).to_contain_text('1.5.20 V1（原生）')
    await expect(second.locator('.account-routing')).to_contain_text('1.5.9（内置默认）')

    fixture.busy_kernels.add(1)
    await open_editor()
    await group.get_by_role('radio', name='1.5.20 V2（交互终端）').click()
    await save.click()
    await expect(dialog).to_have_count(0)
    await expect(routing).to_contain_text('1.5.20 V1（原生）')
    await expect(routing).to_contain_text('待切换至 1.5.20 V2（交互终端）')
    await page.reload()
    await open_editor()
    await expect(dialog).to_contain_text('等待切换到 1.5.20 V2（交互终端）')
    await dialog.get_by_role('button', name='取消', exact=True).click()
    fixture.settle_kernel(1)
    await page.reload()
    await expect(routing).to_contain_text('1.5.20 V2（交互终端）')
    await expect(routing).not_to_contain_text('待切换至')

    fixture.broken_kernels.add(1)
    await open_editor()
    await group.get_by_role('radio', name='1.5.20 V1（原生）').click()
    await save.click()
    await expect(dialog.get_by_role('alert').filter(has_text='归档摘要失配')).to_be_visible()
    await expect(dialog).to_contain_text('当前生效 1.5.20 V2（交互终端）')
    await expect(group.get_by_role('radio', name='1.5.20 V1（原生）')).to_be_checked()
    fixture.broken_kernels.discard(1)
    await save.click()
    await expect(dialog).to_have_count(0)

    fixture.kernels[2]['current'] = {'kernel':'f'*64, 'preset':None, 'source_version':'1.5.20', 'backend':'agy'}
    await page.reload()
    await expect(second.locator('.account-routing')).to_contain_text('原生历史登记')
    await second.get_by_role('button', name='编辑', exact=True).click()
    await expect(dialog).to_contain_text('ffffffffffff')
    await expect(group.get_by_role('radio', checked=True)).to_have_count(0)
    writes = len([write for write in fixture.writes if write['path'].endswith('/agy-kernel')])
    await save.click()
    await expect(dialog).to_have_count(0)
    assert writes == len([write for write in fixture.writes if write['path'].endswith('/agy-kernel')])


async def main():
    """验证实际DOM、差异载荷及授权目标。@return 无。"""
    fixture = PlatformFixture()
    errors = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(viewport={'width':1440,'height':1000})
        await context.route('**/*',fixture.route)
        await context.add_init_script("localStorage.setItem('claude-code-gateway_auth','synthetic-only')")
        page = await context.new_page()
        page.on('pageerror',lambda error: errors.append(str(error)))
        await page.goto(BASE+'/')
        await expect(page.locator('.account-card')).to_have_count(3)
        first = page.locator('.account-card').filter(has_text='AGY账号1')
        second = page.locator('.account-card').filter(has_text='AGY账号2')
        await expect(first.locator('.account-usage-windows')).to_have_count(0)
        await expect(first.locator('.account-plan')).to_have_text('Ultra')
        await expect(second.locator('.account-plan')).to_have_text('Pro')
        health = first.locator('.account-health')
        await expect(health).to_have_attribute('data-tone', 'warning')
        await expect(health.locator('.account-health-message')).to_have_text('Gemini 额度已用尽 · 在途 1 个请求')
        await expect(second.locator('.account-health')).not_to_contain_text('额度已用尽')
        windows = first.locator('.agy-quota-window')
        await expect(windows.first).to_contain_text('5 小时')
        await expect(windows.first.locator('.agy-quota-value')).to_have_text('已用 100% · 剩余 0%')
        assert await windows.first.locator('.usage-window-bar i').evaluate('e=>e.style.width') == '100%'
        await expect(windows.first.locator('.usage-window-bar i')).to_have_css('background-color', await token_color(page, '--ui-color-danger'))
        await expect(windows.nth(1)).to_contain_text('额度未知')
        await expect(windows.nth(1).locator('.usage-window-bar')).to_have_count(0)
        await expect(first.locator('.agy-gateway-windows')).to_have_count(0)
        await expect(first.locator('.account-work-status')).to_have_count(0)
        await expect(second.locator('.agy-account-usage')).to_contain_text('未刷新')
        # 反重力账号与 CC 账号同样按调度优先级展示并进入调度详情（主线 aa2ad36e 起不再显示「低负载优先」）。
        await expect(first.locator('.account-routing')).to_contain_text('调度优先级')
        await expect(first.locator('.account-routing')).to_contain_text('1.5.9（内置默认）')
        await expect(first.locator('.account-live-metrics button')).to_have_count(4)
        await expect(first.locator('.account-live-metrics button').nth(1)).to_contain_text('5')
        await expect(first.locator('.account-live-metrics button').nth(3)).to_contain_text('在途请求')
        await first.get_by_role('button',name='编辑',exact=True).click()
        dialog = page.get_by_role('dialog')
        switch = dialog.get_by_role('checkbox',name='系统提示词同形体转换')
        policy = dialog.get_by_role('combobox', name='客户端系统提示词')
        await expect(switch).not_to_be_checked()
        await expect(policy).to_contain_text('作为独立系统指令发送（默认）')
        await expect(dialog.get_by_role('combobox',name='账号平台')).to_be_disabled()
        await switch.check()
        await policy.click()
        await page.get_by_role('option', name='放入用户提醒', exact=True).click()
        await asyncio.sleep(5.2)
        await expect(switch).to_be_checked()
        await expect(policy).to_contain_text('放入用户提醒')
        await dialog.get_by_role('button',name='保存修改',exact=True).click()
        await expect(dialog).to_have_count(0)
        assert fixture.writes[-1]['body'] == {
            'agy_system_prompt_homoglyph_enabled': True,
            'client_system_prompt_policy': 'user_reminder',
        }, fixture.writes[-1]
        await first.get_by_role('button',name='编辑',exact=True).click()
        progress = dialog.get_by_role('checkbox', name='进度提示')
        position = dialog.get_by_role('combobox', name='进度提示位置')
        await expect(progress).not_to_be_checked()
        await expect(position).to_have_count(0)
        await progress.check()
        await expect(position).to_contain_text('追加到用户提醒')
        await position.click()
        await page.get_by_role('option', name='追加到系统提示词').click()
        await dialog.get_by_role('button',name='保存修改',exact=True).click()
        await expect(dialog).to_have_count(0)
        assert fixture.writes[-1]['body'] == {'agy_progress_prompt': 'system'}, fixture.writes[-1]
        await first.get_by_role('button',name='编辑',exact=True).click()
        await expect(progress).to_be_checked()
        await expect(position).to_contain_text('追加到系统提示词')
        await expect(policy).to_contain_text('放入用户提醒')
        await dialog.get_by_role('button',name='取消',exact=True).click()
        await second.get_by_role('button',name='编辑',exact=True).click()
        await expect(progress).not_to_be_checked()
        await expect(switch).not_to_be_checked()
        await expect(policy).to_contain_text('作为独立系统指令发送（默认）')
        await dialog.get_by_role('button',name='取消',exact=True).click()
        await first.get_by_role('button',name='详情',exact=True).click()
        await expect(dialog.locator('.account-model-list')).to_be_hidden()
        await dialog.locator('.account-capabilities summary').filter(has_text='可用模型').click()
        await expect(dialog.locator('.account-model-list')).to_contain_text('gemini-synthetic')
        await expect(dialog).to_contain_text('平台额度')
        await expect(dialog.locator('.agy-gateway-windows')).to_contain_text('0 Token')
        await expect(dialog.locator('.agy-gateway-windows')).to_contain_text('部分记录')
        await expect(dialog.locator('.account-overview-control .account-overview-note')).to_have_count(0)
        await dialog.locator('summary').filter(has_text='按模型查看').click()
        await expect(dialog.locator('.agy-model-quotas')).to_contain_text('已用 60% · 剩余 40%')
        await expect(dialog.locator('.agy-model-quotas .usage-window-bar i')).to_have_css('background-color', await token_color(page, '--ui-color-warning'))
        await dialog.locator('summary').filter(has_text='套餐与来源').click()
        await expect(dialog.locator('.account-plan')).to_have_text('Ultra')
        await expect(dialog.locator('.account-provider-details')).to_contain_text('Pro')
        await expect(dialog.locator('.account-provider-details')).to_contain_text('Google AI Ultra')
        await expect(dialog.locator('.account-provider-details pre')).to_have_count(0)
        # 工作区页签为分段控件（role=radio）；反重力账号同样有调度页签，概览「调度详情」可进入。
        await expect(dialog.locator('.account-workspace-tabs').get_by_role('radio',name='环境与诊断',exact=True)).to_have_count(1)
        await expect(dialog.locator('.account-workspace-tabs').get_by_role('radio',name='调度')).to_have_count(1)
        await expect(dialog.get_by_role('button',name='调度详情')).to_have_count(1)
        await page.keyboard.press('Escape')
        await first.get_by_role('button',name='编辑',exact=True).click()
        await dialog.get_by_role('button',name='重新授权',exact=True).click()
        oauth = page.locator('.approved-oauth-dialog')
        await expect(oauth.get_by_role('combobox',name='授权平台')).to_contain_text('Antigravity')
        picker = oauth.locator('.proxy-picker-trigger')
        await expect(picker).to_contain_text('当前合成线路')
        await picker.click()
        await page.get_by_role('button',name='新合成线路',exact=False).click()
        await expect(picker).to_contain_text('新合成线路')
        await oauth.get_by_role('button',name='生成授权链接',exact=True).click()
        await expect(oauth.get_by_role('link',name='点击打开授权页面 ↗')).to_be_visible()
        assert fixture.oauth_sessions['a'*32] == {
            'account_id': 1, 'platform': 'antigravity', 'replace_proxy': True,
            'proxy_id': fixture.selected_proxy['id'], 'proxy_revision': fixture.selected_proxy['revision'],
        }
        await oauth.get_by_role('textbox',name='授权码',exact=True).fill('synthetic-code')
        await oauth.get_by_role('button',name='完成授权',exact=True).click()
        await expect(oauth).to_contain_text('已保存到原账号')
        await oauth.get_by_role('button',name='完成',exact=True).click()
        await expect(dialog.locator('.proxy-picker-trigger')).to_contain_text('新合成线路')
        await dialog.get_by_role('button',name='重新授权',exact=True).click()
        await expect(picker).to_contain_text('新合成线路')
        await page.keyboard.press('Escape')
        await dialog.get_by_role('button',name='取消',exact=True).click()
        fixture.held_generate=asyncio.Event()
        await page.get_by_role('button',name='授权登录',exact=True).click()
        await oauth.get_by_role('combobox',name='授权平台').click()
        await page.get_by_role('option',name='Antigravity',exact=True).click()
        await oauth.get_by_role('button',name='生成授权链接',exact=True).click()
        for _ in range(100):
            if 'b'*32 in fixture.oauth_sessions: break
            await asyncio.sleep(.05)
        else: raise AssertionError('原生成请求尚未进入')
        await page.keyboard.press('Escape')
        await expect(oauth).to_have_count(0)
        await page.get_by_role('button',name='授权登录',exact=True).click()
        fixture.held_generate.set()
        for _ in range(100):
            if any('/'+('b'*32)+'/cancel' in write['path'] for write in fixture.writes): break
            await asyncio.sleep(.05)
        else: raise AssertionError('迟到的原生会话未被取消')
        await expect(oauth.get_by_role('combobox',name='授权平台')).to_contain_text('Claude Code')
        await expect(oauth.get_by_role('link',name='点击打开授权页面 ↗')).to_have_count(0)
        await page.keyboard.press('Escape')
        fixture.held_generate=None
        await page.get_by_role('combobox',name='平台筛选').click()
        await page.get_by_role('option',name='Claude Code',exact=True).click()
        await expect(page.locator('.account-card')).to_have_count(1)
        await expect(page.locator('.account-card')).to_contain_text('CC兼容账号')
        await page.locator('.account-card').get_by_role('button', name='编辑', exact=True).click()
        await expect(dialog.get_by_role('radiogroup', name='转发方式')).to_be_visible()
        await expect(dialog.get_by_role('radiogroup', name='请求内核')).to_have_count(0)
        await dialog.get_by_role('button', name='取消', exact=True).click()
        await page.get_by_role('combobox',name='平台筛选').click()
        await page.get_by_role('option',name='Antigravity',exact=True).click()
        await expect(page.locator('.account-card')).to_have_count(2)
        # 同一个自定义账号名下覆盖旧快照和缺失值，避免名称本身影响订阅标签。
        old_data = fixture.accounts[1]['usage_data']
        old_data['capabilities']['provider'] = {}
        old_data['platform_quota'] = {'status':'partial','checked_at_ms':0,'tier':'Google AI Ultra','plan':'Pro'}
        await page.reload()
        await expect(second.locator('.account-plan')).to_have_text('Ultra')
        old_data['platform_quota']['tier'] = '  '
        await page.reload()
        await expect(second.locator('.account-plan')).to_have_text('Pro')
        del old_data['platform_quota']
        await page.reload()
        await expect(second).to_be_visible()
        await expect(second.locator('.account-plan')).to_have_count(0)
        # 同一账号先尝试自动恢复，之后独立区分人工核对和明确要求重授权。
        for recovery, label in [('retrying', '正在恢复凭据'), ('needs_check', '凭据需核对'),
                ('reauthorization_required', '需要重新授权')]:
            fixture.accounts[1]['credential_state'] = {'phase': 'reconcile', 'generation': 2,
                'recovery_status': recovery, 'first_failure': 'identity_check'}
            await page.reload()
            await expect(second.get_by_role('status').filter(has_text=label)).to_contain_text('首次失败阶段 核对账号身份')
            await expect(first.get_by_text('首次失败阶段', exact=False)).to_have_count(0)
        await verify_kernels(page, fixture, first, second)
        await page.set_viewport_size({'width':390,'height':844})
        await first.get_by_role('button',name='编辑',exact=True).click()
        assert await dialog.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
        await expect(switch).to_be_checked()
        await expect(policy).to_contain_text('放入用户提醒')
        output = ROOT/'.trellis/.runtime/agy-account-ui-390.png'
        output.parent.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(output))
        assert not errors,errors
        print(json.dumps({'passed':True,'platform_filter':True,'independent_switches':True,'draft_survives_poll':True,'late_native_session_cancelled':True,
            'reauth_original_account':True,'kernel_selection':True,'mobile_390':True,'model_submissions':0},ensure_ascii=False))
        await browser.close()


if __name__=='__main__':
    asyncio.run(main())
