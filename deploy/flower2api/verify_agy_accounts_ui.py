"""使用正式前端构建验证平台、两账号策略及原生授权交互，API均为合成。"""
import asyncio
import copy
import json
import re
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
            ]}, {'name': 'Claude and GPT models', 'windows': [
                {'id': '3p-5h', 'period': '5h', 'remaining_fraction': 0.18, 'reset_at': '2099-01-01T06:00:00Z'},
                {'id': '3p-weekly', 'period': 'weekly', 'remaining_fraction': 0.6, 'reset_at': '2025-01-01T00:00:00Z'},
            ]}]},
            'models': {'observed_at_ms': now, 'items': [
                {'model': 'gemini-synthetic', 'remaining_fraction': 0.4, 'reset_at': None},
            ]},
        }
        self.accounts[0]['agy_quota_exhaustion'] = {'gemini_until': '2099-01-01T05:00:00Z'}
        self.accounts[0]['agy_group_request_usage'] = {
            'recorded_since': '2026-09-11T12:00:00Z',
            'gemini': {
                'five_hour': self.usage(128, 845000, 4.85, estimate=4.85),
                'seven_day': self.usage(3, 1520, 0.02, basis='rolling', partial=1),
            },
            'claude_gpt': {
                'five_hour': self.usage(24, 9000, 6.16, estimate=7.51),
                'seven_day': self.usage(5, 7000, 0, basis='rolling', unpriced=5),
            },
        }
        summary = copy.deepcopy(self.summary)
        summary['config'].update(reset_weight=.2, queue_weight=.2)
        summary['groups'] = {
            'gemini': {
                'label': 'Gemini Models',
                'factors': dict(summary['factors'], score=.842, quota=0, quota_state='observed',
                                reset=.83, queue=.9, wait_score=.86, wait_basis='pacing', estimated_wait_ms=200),
                'capacity': dict(summary['capacity'], immediate=False, can_queue=False, reason='quota_exhausted'),
                'quota_exhausted': True, 'usage_limit_reached': True,
            },
            'claude_gpt': {
                'label': 'Claude and GPT models',
                'factors': dict(summary['factors'], score=.615, quota=.18, quota_state='reset_pending',
                                reset=.28, queue=.9, wait_score=.67, wait_basis='pacing', estimated_wait_ms=200),
                'capacity': dict(summary['capacity'], immediate=False, can_queue=False, reason='usage_limit_reached'),
                'quota_exhausted': False, 'usage_limit_reached': True,
            },
        }
        summary.update(factors=summary['groups']['claude_gpt']['factors'],
                       capacity=summary['groups']['gemini']['capacity'], submissions_last_60s=5)
        self.accounts[0].update(current_concurrency=1, active_requests=1, rpm_current=5, queued_requests=2,
                                v3_scheduling=summary, five_hour_usage_limit_percent=70, seven_day_usage_limit_percent=90)
        self.oauth_sessions = {}
        self.held_generate = None
        self.kernels = {i: {'current': self.kernel_identity('1.5.20-v2'), 'pending': None,
            'revision': None, 'error': None} for i in (1, 2)}
        self.kernels[2]['current'] = {'kernel': None, 'preset': None, 'source_version': '1.5.9', 'backend': 'agy'}
        self.busy_kernels = set()
        self.broken_kernels = set()
        self.usage_eligibility_url = {}

    @staticmethod
    def usage(requests, tokens, cost, *, basis='quota', partial=0, unpriced=0, estimate=None):
        """构造账本窗口。@param requests 请求数。@param tokens Token 数。@param cost 已知费用。
        @param basis 统计口径。@param partial 部分记录。@param unpriced 未计价记录。@param estimate 估算。@return 窗口。"""
        return dict(requests=requests, tokens=tokens, cost_usd=cost, unpriced_requests=unpriced,
                    partial_requests=partial, starts_at='2026-09-11T12:00:00Z', ends_at='2099-01-01T05:00:00Z',
                    basis=basis, coverage_complete=not (partial or unpriced), estimated_total_cost_usd=estimate)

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
        scheduling = re.fullmatch(r'/admin/accounts/(\d+)/scheduling(/sessions)?', path)
        if scheduling and int(scheduling[1]) in (1, 2):
            account_id = int(scheduling[1])
            account = next(item for item in self.accounts if item['id'] == account_id)
            summary = copy.deepcopy(account.get('v3_scheduling', self.summary))
            self.scheduling_reads.append(route.request.url)
            now = int(time.time() * 1000)
            summary.update(observed_at_ms=now, history_available_from_ms=now-300000, next_send_at_ms=now+400)
            if scheduling[2]:
                return await self.respond(route, dict(page=1, page_size=20, observed_at_ms=now, total=1, items=[
                    dict(session_key='abcdef123456'+'0'*52, account_id=account_id, created_at_ms=now-60_000,
                         last_seen_at_ms=now-1_000, expires_at_ms=now+600_000, phases=summary['phases']),
                ]))
            snapshot = dict(observed_at_ms=now, history_available_from_ms=now-300000, history_truncated=False,
                            dropped_events=0, submissions_last_60s=summary['submissions_last_60s'], requests=[],
                            events=[dict(request_id='synthetic', account_id=account_id, submitted_at_ms=now-1_500)])
            return await self.respond(route, dict(summary=summary, snapshot=snapshot))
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
        usage_match = re.fullmatch(r'/admin/accounts/(\d+)/usage', path)
        if usage_match and route.request.method == 'POST':
            target_id = int(usage_match[1])
            if target_id in self.usage_eligibility_url:
                target = next(item for item in self.accounts if item['id'] == target_id)
                now = int(time.time() * 1000)
                quota = copy.deepcopy(target['usage_data'].get('platform_quota') or {'status': 'unavailable', 'checked_at_ms': 0})
                quota['eligibility_error'] = 'AGY 账号需要完成 Google 资格验证'
                quota['validation_url'] = self.usage_eligibility_url[target_id]
                quota['eligibility_checked_at_ms'] = now
                target['usage_data']['platform_quota'] = quota
                return await self.respond(route, {
                    'status': 'error',
                    'message': 'service unavailable: AGY 账号需要完成 Google 资格验证',
                })
        return await super().route(route)


async def verify_kernels(page, fixture, first, second):
    """使用实际账号表单验收单 V2 选项、历史 V1 退役提示、保存载荷、失败重试与新会话读回。@param page 页面。@param fixture 合成接口。@param first 主账号卡。@param second 隔离卡。@return 无。"""
    dialog = page.get_by_role('dialog')
    group = dialog.get_by_role('radiogroup', name='请求内核')
    save = dialog.get_by_role('button', name='保存修改', exact=True)
    second_routing = second.locator('.account-routing')

    async def open_editor(card):
        await card.get_by_role('button', name='编辑', exact=True).click()
        await expect(group.get_by_role('radio', name='1.5.20 V2（交互终端）')).to_be_enabled()

    await open_editor(first)
    await expect(group.get_by_role('radio')).to_have_count(2)
    await expect(group.get_by_role('radio', name='1.5.20 V2（交互终端）')).to_be_checked()
    await expect(group.get_by_role('radio', name='1.6.1 V2（交互终端）')).to_be_enabled()
    await expect(dialog.get_by_role('combobox', name='客户端系统提示词')).to_contain_text('保留客户端扩展上下文')
    await expect(dialog).not_to_contain_text('V1 沿用原设置')
    # 验证 1.6.1 V2 灰度切换、卡片回读及切回 1.5.20 V2。
    await group.get_by_role('radio', name='1.6.1 V2（交互终端）').click()
    await save.click()
    await expect(dialog).to_have_count(0)
    await expect(first.locator('.account-routing')).to_contain_text('1.6.1 V2（交互终端）')
    await page.reload()
    await open_editor(first)
    await expect(group.get_by_role('radio', name='1.6.1 V2（交互终端）')).to_be_checked()
    await group.get_by_role('radio', name='1.5.20 V2（交互终端）').click()
    await save.click()
    await expect(dialog).to_have_count(0)
    await expect(first.locator('.account-routing')).to_contain_text('1.5.20 V2（交互终端）')
    await expect(second_routing).to_contain_text('1.5.9（已退役）')

    fixture.kernels[2]['current'] = {'kernel':'f'*64, 'preset':None, 'source_version':'1.5.20', 'backend':'agy'}
    await page.reload()
    await expect(second_routing).to_contain_text('1.5.20 V1（已退役） · ffffffffffff')
    await open_editor(second)
    await expect(dialog).to_contain_text('ffffffffffff')
    await expect(group.get_by_role('radio', checked=True)).to_have_count(0)
    writes = len([write for write in fixture.writes if write['path'].endswith('/agy-kernel')])
    await save.click()
    await expect(dialog).to_have_count(0)
    assert writes == len([write for write in fixture.writes if write['path'].endswith('/agy-kernel')])

    fixture.broken_kernels.add(2)
    await open_editor(second)
    await group.get_by_role('radio', name='1.5.20 V2（交互终端）').click()
    await save.click()
    await expect(dialog.get_by_role('alert').filter(has_text='归档摘要失配')).to_be_visible()
    await expect(dialog).to_contain_text('当前生效 1.5.20 V1（已退役）')
    await expect(group.get_by_role('radio', name='1.5.20 V2（交互终端）')).to_be_checked()
    fixture.broken_kernels.discard(2)
    fixture.busy_kernels.add(2)
    await save.click()
    await expect(dialog).to_have_count(0)
    await expect(second_routing).to_contain_text('1.5.20 V1（已退役）')
    await expect(second_routing).to_contain_text('待切换至 1.5.20 V2（交互终端）')
    await page.reload()
    await open_editor(second)
    await expect(dialog).to_contain_text('等待切换到 1.5.20 V2（交互终端）')
    await dialog.get_by_role('button', name='取消', exact=True).click()
    fixture.settle_kernel(2)
    await page.reload()
    await expect(second_routing).to_contain_text('1.5.20 V2（交互终端）')
    await expect(second_routing).not_to_contain_text('待切换至')


async def verify_cost_windows(page, scope):
    """通过实际气泡核对四个分组周期。@param page 浏览器页面。@param scope 卡片或概览用量区。@return 无。"""
    await expect(scope.locator('.agy-quota-group')).to_have_count(2)
    await expect(scope.locator('.usage-stats')).to_have_count(4)
    for group, period, summary, expected in [
        ('Gemini', '5 小时', '128 请求', ['845,000', '预计总费用', '$4.85']),
        ('Gemini', '每周', '最近 7 天', ['1,520', '1 次请求用量不完整']),
        ('Claude/GPT', '5 小时', '24 请求', ['9,000', '$6.16', '$7.51']),
        ('Claude/GPT', '每周', '费用未知', ['7,000', '5 次请求费用未知']),
    ]:
        trigger = scope.get_by_role('button', name=f'查看{group} {period}完整费用统计', exact=True)
        await expect(trigger).to_contain_text(summary)
        await trigger.hover()
        bubble = page.locator('.usage-cost-bubble').filter(has_text=f'{group} · {period}用量统计')
        await expect(bubble.locator('header')).to_contain_text(f'{group} · {period}用量统计')
        await expect(bubble).to_be_visible()
        for text in expected:
            await expect(bubble).to_contain_text(text)
        await page.mouse.move(1, 1)
        await expect(bubble).to_have_count(0)


async def verify_group_scheduling(page, fixture, dialog, card):
    """切换调度组只更新模型组指标。@param page 页面。@param fixture 合成接口。@param dialog 账号工作区。@param card 账号卡。@return 无。"""
    await dialog.get_by_role('button', name='调度详情', exact=True).click()
    group = dialog.get_by_role('radiogroup', name='调度模型组')
    gemini = group.get_by_role('radio', name='Gemini 84.2')
    claude = group.get_by_role('radio', name='Claude / GPT 61.5')
    metrics = dialog.locator('.scheduling-metrics')
    await expect(gemini).to_be_checked()
    await expect(metrics).to_contain_text('模型组额度已用尽')
    await expect(metrics).to_contain_text('84.2')
    await expect(metrics.locator('.fui-entity-block')).to_have_count(4)
    factors = dialog.locator('.scheduling-factors')
    await expect(factors.locator('.scheduling-factor-label')).to_have_count(6)
    await expect(factors.locator('.scheduling-factor-label').nth(1)).to_have_text('额度0')
    phases = dialog.locator('.scheduling-phases')
    await expect(phases).to_contain_text('已绑定／活跃会话 3 / 2')
    sessions = dialog.locator('.scheduling-sessions')
    await expect(sessions.get_by_text('abcdef123456', exact=True)).to_be_visible()
    await expect(dialog.locator('.scheduling-event')).to_have_count(1)
    reads = len(fixture.scheduling_reads)
    await claude.click()
    await expect(claude).to_be_checked()
    await expect(metrics).to_contain_text('已达用量上限')
    await expect(metrics).to_contain_text('61.5')
    await expect(factors.locator('.scheduling-factor-label').nth(1)).to_have_text('额度18')
    await expect(dialog.get_by_text('旧额度周期已结束，等待自动刷新用量。')).to_be_visible()
    await expect(phases).to_contain_text('已绑定／活跃会话 3 / 2')
    await expect(sessions.get_by_text('abcdef123456', exact=True)).to_be_visible()
    await expect(dialog.locator('.scheduling-event')).to_have_count(1)
    assert len(fixture.scheduling_reads) == reads, fixture.scheduling_reads[reads:]
    await page.keyboard.press('Escape')
    await card.locator('.account-routing > button').click()
    await expect(gemini).to_be_checked()
    await page.keyboard.press('Escape')


async def verify_routing_geometry(page, card):
    """核对小屏与多列的内核文字、评分胶囊及边界。@param page 页面。@param card AGY 账号卡。@return 无。"""
    for scheme in ('light', 'dark'):
        await page.emulate_media(color_scheme=scheme)
        await expect(page.locator('html')).to_have_attribute('data-ui-scheme', scheme)
        for width in (390, 1440, 1680):
            await page.set_viewport_size({'width':width, 'height':1000})
            routing = card.locator('.account-routing')
            kernel = routing.locator('.account-routing-kernel-name')
            await expect(kernel).to_have_text('1.5.20 V2（交互终端）')
            geometry = await routing.evaluate("""row => {
              const name = row.querySelector('.account-routing-kernel-name');
              const badge = row.querySelector('.account-score-groups');
              const button = row.querySelector('button');
              const chars = document.createRange();
              chars.selectNodeContents(name);
              const text = chars.getBoundingClientRect();
              const right = badge.getBoundingClientRect();
              return {
                badgeWidth: right.width,
                badgeClipped: badge.scrollWidth > badge.clientWidth + 1,
                kernelFits: text.right <= button.getBoundingClientRect().left + 1 && chars.getClientRects().length === 1,
                rowFits: row.scrollWidth <= row.clientWidth + 1
              };
            }""")
            assert geometry['badgeWidth'] <= 116 and geometry['kernelFits'] and geometry['rowFits'] and not geometry['badgeClipped'], (scheme, width, geometry)
    await page.emulate_media(color_scheme='light')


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
        await page.get_by_role('button', name='添加账号', exact=True).click()
        create = page.get_by_role('dialog')
        await create.get_by_role('combobox', name='账号平台').click()
        await page.get_by_role('option', name='Antigravity', exact=True).click()
        choice = create.get_by_role('combobox', name='客户端系统提示词')
        await expect(choice).to_contain_text('作为独立系统指令发送（默认）')
        items = create.locator('.agy-extension-items')
        await expect(items).to_have_count(0)
        await choice.click()
        await page.get_by_role('option', name='保留客户端扩展上下文', exact=True).click()
        await expect(create).to_contain_text('V2 新会话使用 AGY 原生系统提示词')
        summary = items.locator('summary')
        await expect(summary).to_contain_text('已开启 0/4')
        await expect(items).not_to_have_attribute('open', '')
        await summary.focus()
        await page.keyboard.press('Enter')
        await expect(items.get_by_role('checkbox')).to_have_count(4)
        for control in await items.get_by_role('checkbox').all():
            await expect(control).not_to_be_checked()
        await summary.blur()
        labels = items.locator('.account-check')
        assert await labels.evaluate_all('xs => xs.every((x, i) => i === 0 || x.getBoundingClientRect().top >= xs[i-1].getBoundingClientRect().bottom)')
        preview = ROOT/'.trellis/.runtime/agy-extension-items-default.png'
        preview.parent.mkdir(parents=True, exist_ok=True)
        await items.screenshot(path=str(preview))
        await items.get_by_role('checkbox', name='剩余令牌提示').check()
        await expect(summary).to_contain_text('已开启 1/4')
        await items.get_by_role('checkbox', name='Claude Code 内置辅助技能').check()
        await expect(summary).to_contain_text('已开启 2/4')
        await create.get_by_role('button', name='取消', exact=True).click()
        await expect(create).to_have_count(0)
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
        await expect(windows.nth(3).locator('.agy-quota-value')).to_have_text('已重置 · 待刷新')
        assert await windows.nth(3).locator('.usage-window-bar i').evaluate('e=>e.style.width') == '0%'
        await expect(windows.nth(3).locator('.agy-quota-reset')).to_have_text('已到重置时间')
        await expect(first.locator('.account-work-status')).to_have_count(0)
        await expect(second.locator('.agy-account-usage')).to_contain_text('未刷新')
        await expect(second.get_by_text('统计待更新', exact=True)).to_have_count(1)
        await expect(second.locator('.agy-account-usage > header small')).to_have_count(0)
        await expect(second.locator('.account-score')).to_have_text('评分待更新')
        await expect(first.locator('.agy-account-usage > header small')).to_have_text(re.compile(r'^\d{2}:\d{2} 更新$'))
        await expect(first.locator('.usage-record-start')).to_have_text('网关记录始于 09/11')
        await expect(windows.first.locator('.agy-quota-limit')).to_contain_text('上限 70%')
        await verify_cost_windows(page, first.locator('.agy-account-usage'))
        # 反重力账号与 CC 账号同样按调度优先级展示并进入调度详情（主线 aa2ad36e 起不再显示「低负载优先」）。
        await expect(first.locator('.account-routing')).to_contain_text('调度优先级')
        await expect(first.locator('.account-routing')).to_contain_text('1.5.20 V2（交互终端）')
        badge = first.locator('.account-score-groups')
        await expect(badge).to_have_count(1)
        await expect(badge.locator('.account-score-group-row')).to_have_text(['Gemini84.2', 'Claude/GPT61.5'])
        await expect(badge.locator('strong').first).to_have_css('font-variant-numeric', 'tabular-nums')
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
        short_limit = dialog.get_by_role('spinbutton', name='5 小时用量上限（%）')
        weekly_limit = dialog.get_by_role('spinbutton', name='7 天用量上限（%）')
        await expect(short_limit).to_have_value('70')
        await expect(weekly_limit).to_have_value('90')
        editor = dialog.locator('.account-editor-form')
        await expect(editor.get_by_text('自动轮询用量', exact=True)).to_have_count(0)
        await expect(editor.get_by_text('允许客户端 Fast Mode', exact=True)).to_have_count(0)
        await expect(editor.get_by_role('heading', name='上游 Session 池')).to_have_count(0)
        await short_limit.fill('80')
        await weekly_limit.fill('95')
        await switch.check()
        await policy.click()
        await page.get_by_role('option', name='放入用户提醒', exact=True).click()
        await asyncio.sleep(5.2)
        await expect(switch).to_be_checked()
        await expect(policy).to_contain_text('放入用户提醒')
        await expect(short_limit).to_have_value('80')
        await dialog.get_by_role('button',name='保存修改',exact=True).click()
        await expect(dialog).to_have_count(0)
        assert fixture.writes[-1]['body'] == {
            'agy_system_prompt_homoglyph_enabled': True,
            'client_system_prompt_policy': 'user_reminder',
            'five_hour_usage_limit_percent': 80,
            'seven_day_usage_limit_percent': 95,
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
        await policy.click()
        await page.get_by_role('option', name='保留客户端扩展上下文', exact=True).click()
        await expect(dialog).to_contain_text('V2 新会话使用 AGY 原生系统提示词')
        await expect(dialog).to_contain_text('含自定义和追加内容')
        await expect(dialog).to_contain_text('Skill 列表和 Hook 补充')
        await expect(summary).to_contain_text('已开启 0/3')
        await dialog.get_by_role('button',name='保存修改',exact=True).click()
        await expect(dialog).to_have_count(0)
        assert fixture.writes[-1]['body'] == {'client_system_prompt_policy': 'native_with_extensions'}
        await first.get_by_role('button',name='编辑',exact=True).click()
        await summary.click()
        identity = items.get_by_role('checkbox', name='客户端模型身份')
        attribution = items.get_by_role('checkbox', name='Git 提交和 PR 自动署名')
        budget = items.get_by_role('checkbox', name='剩余令牌提示')
        await identity.check()
        await attribution.check()
        await expect(summary).to_contain_text('已开启 2/3')
        await dialog.get_by_role('button',name='保存修改',exact=True).click()
        await expect(dialog).to_have_count(0)
        assert fixture.writes[-1]['body'] == {'agy_keep_model_identity': True, 'agy_keep_git_attribution': True}
        await first.get_by_role('button',name='编辑',exact=True).click()
        await summary.click()
        await expect(identity).to_be_checked()
        await expect(attribution).to_be_checked()
        await expect(budget).not_to_be_checked()
        await identity.uncheck()
        await dialog.get_by_role('button',name='保存修改',exact=True).click()
        await expect(dialog).to_have_count(0)
        assert fixture.writes[-1]['body'] == {'agy_keep_model_identity': False}
        # 自动压缩阈值：非法写法在提交前提示，合法简写规范为大写后保存并回读。
        await first.get_by_role('button',name='编辑',exact=True).click()
        await expect(policy).to_contain_text('保留客户端扩展上下文')
        compact = dialog.get_by_role('textbox', name='自动压缩阈值')
        await expect(compact).to_have_value('')
        await expect(compact).to_have_attribute('placeholder', re.compile('AGY 默认'))
        writes = len(fixture.writes)
        await compact.fill('120%')
        await dialog.get_by_role('button',name='保存修改',exact=True).click()
        await expect(page.get_by_text(re.compile('自动压缩阈值须为正整数')).first).to_be_visible()
        assert len(fixture.writes) == writes, fixture.writes[writes:]
        await compact.fill(' 800k ')
        await dialog.get_by_role('button',name='保存修改',exact=True).click()
        await expect(dialog).to_have_count(0)
        assert fixture.writes[-1]['body'] == {'agy_auto_compact_override': '800K'}, fixture.writes[-1]
        await first.get_by_role('button',name='编辑',exact=True).click()
        await expect(compact).to_have_value('800K')
        await dialog.get_by_role('button',name='取消',exact=True).click()
        await second.get_by_role('button',name='编辑',exact=True).click()
        await expect(progress).not_to_be_checked()
        await expect(switch).not_to_be_checked()
        await expect(policy).to_contain_text('作为独立系统指令发送（默认）')
        await expect(compact).to_have_value('')
        await dialog.get_by_role('button',name='取消',exact=True).click()
        await first.get_by_role('button',name='详情',exact=True).click()
        await expect(dialog.locator('.account-model-list')).to_be_hidden()
        await dialog.locator('.account-capabilities summary').filter(has_text='可用模型').click()
        await expect(dialog.locator('.account-model-list')).to_contain_text('gemini-synthetic')
        await expect(dialog).to_contain_text('平台额度')
        await expect(dialog.locator('.account-score-inline-groups .account-score-group-row')).to_have_text(['Gemini84.2', 'Claude/GPT61.5'])
        await verify_cost_windows(page, dialog.locator('.agy-account-usage'))
        await expect(dialog.locator('.account-overview-control .account-overview-note')).to_have_count(0)
        await expect(dialog.locator('[data-agy-auto-compact-value]')).to_have_text('800K')
        await dialog.locator('summary').filter(has_text='按模型查看').click()
        await expect(dialog.locator('.agy-model-quotas')).to_contain_text('已用 60% · 剩余 40%')
        await expect(dialog.locator('.agy-model-quotas .usage-window-bar i')).to_have_css('background-color', await token_color(page, '--ui-color-warning'))
        await expect(dialog.locator('.agy-model-quotas .usage-stats')).to_have_count(0)
        await expect(dialog.locator('.agy-model-quotas').get_by_text('统计待更新', exact=True)).to_have_count(0)
        await dialog.locator('summary').filter(has_text='套餐与来源').click()
        await expect(dialog.locator('.account-plan')).to_have_text('Ultra')
        await expect(dialog.locator('.account-provider-details')).to_contain_text('Pro')
        await expect(dialog.locator('.account-provider-details')).to_contain_text('Google AI Ultra')
        await expect(dialog.locator('.account-provider-details pre')).to_have_count(0)
        # 工作区页签为分段控件（role=radio）；反重力账号同样有调度页签，概览「调度详情」可进入。
        await expect(dialog.locator('.account-workspace-tabs').get_by_role('radio',name='环境与诊断',exact=True)).to_have_count(1)
        await expect(dialog.locator('.account-workspace-tabs').get_by_role('radio',name='调度')).to_have_count(1)
        await expect(dialog.get_by_role('button',name='调度详情')).to_have_count(1)
        await verify_group_scheduling(page, fixture, dialog, first)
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
        # 模拟 HTTP 非安全上下文 / 剪贴板权限拒绝时，复制链接必须在弹窗焦点域内选中完整链接并调用 execCommand('copy')。
        expected_url = await oauth.get_by_role('link',name='点击打开授权页面 ↗').get_attribute('href')
        await page.evaluate("""() => {
            window.__copyProbe = null;
            const originalExec = document.execCommand.bind(document);
            const originalClipboard = navigator.clipboard;
            Object.defineProperty(navigator, 'clipboard', { configurable: true, get: () => undefined });
            document.execCommand = (cmd) => {
                if (cmd === 'copy') {
                    const active = document.activeElement;
                    window.__copyProbe = {
                        inDialog: !!active?.closest?.('[role="dialog"]'),
                        tag: active?.tagName || '',
                        selected: active && 'value' in active ? active.value.slice(active.selectionStart, active.selectionEnd) : '',
                    };
                    Object.defineProperty(navigator, 'clipboard', { configurable: true, get: () => originalClipboard });
                    document.execCommand = originalExec;
                    return true;
                }
                return originalExec(cmd);
            };
        }""")
        await oauth.get_by_role('button',name='复制链接',exact=True).click()
        probe = await page.evaluate("() => window.__copyProbe")
        assert probe == {'inDialog': True, 'tag': 'TEXTAREA', 'selected': expected_url}, probe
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
        await expect(items).to_have_count(0)
        await policy.click()
        await expect(page.get_by_role('option', name='保留客户端扩展上下文', exact=True)).to_have_count(0)
        await page.keyboard.press('Escape')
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
        # 跨日局部刷新回退应展示日期与上次读数时刻，避免误导为当天最新读数；
        # 同时验证 1970-01-01T00:00:00+00:00 零值哨兵不被误判为「已重置 · 待刷新」。
        now_ms = int(time.time() * 1000)
        old_data['platform_quota'] = {
            'status': 'partial', 'plan': 'Pro', 'tier': 'Google AI Ultra', 'checked_at_ms': now_ms,
            'groups': {'observed_at_ms': now_ms - 2 * 86400 * 1000, 'items': [
                {'name': 'Gemini Models', 'windows': [
                    {'id': 'gemini-weekly', 'period': 'weekly', 'remaining_fraction': 0, 'reset_at': '2099-01-01T00:00:00Z'},
                ]},
                {'name': 'Claude and GPT models', 'windows': [
                    {'id': '3p-5h', 'period': '5h', 'remaining_fraction': 1, 'reset_at': '1970-01-01T00:00:00+00:00'},
                ]},
            ]},
            'models': {'observed_at_ms': now_ms, 'items': []},
        }
        await page.reload()
        await expect(second.locator('.agy-account-usage > header small')).to_have_text(re.compile(r'^\d{2}/\d{2} \d{2}:\d{2} 更新$'))
        await expect(second.locator('.agy-quota-note')).to_have_text(re.compile(r'^共享额度为上次读数（\d{2}/\d{2} \d{2}:\d{2}）$'))
        sentinel_row = second.locator('.agy-quota-window').nth(2)
        await expect(sentinel_row.locator('.agy-quota-value')).to_have_text('已用 0% · 剩余 100%')
        await expect(sentinel_row.locator('.agy-quota-reset')).to_have_count(0)
        old_data['platform_quota']['tier'] = '  '
        await page.reload()
        await expect(second.locator('.account-plan')).to_have_text('Pro')
        del old_data['platform_quota']
        await page.reload()
        await expect(second).to_be_visible()
        await expect(second.locator('.account-plan')).to_have_count(0)
        # 资格验证失败时，无需展开详情即可在账号卡片直接展示固定提示、合规外链与复制按钮，并保留历史额度读数。
        valid_verify_url = 'https://accounts.google.com/v3/signin/continue?plt=SYNTHETIC_VERIFY_LINK'
        old_data['platform_quota'] = {
            'status': 'ok', 'plan': 'Pro', 'tier': 'Google AI Pro', 'checked_at_ms': now_ms,
            'eligibility_error': 'AGY 账号需要完成 Google 资格验证',
            'validation_url': valid_verify_url,
            'eligibility_checked_at_ms': now_ms,
            'groups': {'observed_at_ms': now_ms, 'items': [
                {'name': 'Gemini Models', 'windows': [
                    {'id': 'gemini-5h', 'period': '5h', 'remaining_fraction': 0.5, 'reset_at': '2099-01-01T00:00:00Z'},
                ]},
            ]},
        }
        await page.reload()
        notice = second.locator('[data-agy-eligibility-notice]')
        await expect(notice).to_be_visible()
        await expect(notice).to_contain_text('AGY 账号需要完成 Google 资格验证')
        await expect(second.locator('.account-health')).to_have_attribute('data-tone', 'warning')
        verify_link = notice.locator('[data-agy-validation-link]')
        await expect(verify_link).to_be_visible()
        await expect(verify_link).to_have_text('前往 Google 验证')
        await expect(verify_link).to_have_attribute('href', valid_verify_url)
        await expect(verify_link).to_have_attribute('target', '_blank')
        await expect(verify_link).to_have_attribute('rel', 'noopener noreferrer')
        copy_btn = notice.locator('[data-agy-validation-copy]')
        await expect(copy_btn).to_be_visible()
        await expect(copy_btn).to_have_text('复制验证链接')
        await page.evaluate("""() => {
          window.__eligCopyProbe = null;
          Object.defineProperty(window, 'isSecureContext', { value: false, configurable: true });
          document.execCommand = command => {
            const active = document.activeElement;
            if (command === 'copy' && active) {
              window.__eligCopyProbe = { tag: active.tagName, selected: active.value };
              return true;
            }
            return false;
          };
        }""")
        await copy_btn.click()
        elig_probe = await page.evaluate("() => window.__eligCopyProbe")
        assert elig_probe == {'tag': 'TEXTAREA', 'selected': valid_verify_url}, elig_probe
        await expect(second.locator('.agy-quota-window')).to_have_count(2)
        # 非法协议、非白名单域名或含空白字符的验证链接须在前端兜底过滤，不渲染外链与复制按钮。
        for bad_url in (
            'javascript:alert(1)',
            'http://accounts.google.com/v3/signin/continue?plt=PLAIN',
            'https://evil.example.test/v3/signin/continue?plt=EVIL',
            'https://accounts.google.com.evil.test/v3/signin/continue?plt=SPOOF',
            'https://accounts.google.com/v3/signin?plt=BAD URL',
        ):
            old_data['platform_quota']['validation_url'] = bad_url
            await page.reload()
            await expect(notice).to_be_visible()
            await expect(notice).to_contain_text('AGY 账号需要完成 Google 资格验证')
            await expect(notice.locator('[data-agy-validation-link]')).to_have_count(0)
            await expect(notice.locator('[data-agy-validation-copy]')).to_have_count(0)
        # Google 服务条款封禁提示以危险色调直接展示在账号卡片，不渲染验证链接按钮并保留历史额度。
        old_data['platform_quota']['eligibility_error'] = 'AGY 账号违反 Google 服务条款已被停用'
        old_data['platform_quota'].pop('validation_url', None)
        await page.reload()
        await expect(notice).to_be_visible()
        await expect(notice).to_have_attribute('data-tone', 'danger')
        await expect(notice).to_contain_text('AGY 账号违反 Google 服务条款已被停用')
        await expect(notice.locator('[data-agy-validation-link]')).to_have_count(0)
        await expect(notice.locator('[data-agy-validation-copy]')).to_have_count(0)
        await expect(second.locator('.agy-quota-window')).to_have_count(2)
        # 资格验证通过并清除字段后，提示条自动消失。
        del old_data['platform_quota']
        await page.reload()
        await expect(second.locator('[data-agy-eligibility-notice]')).to_have_count(0)
        # 手动点击「用量」返回带 service unavailable: 前缀的资格验证失败时，应立即回读并渲染链接且不重复输出原始前缀。
        manual_verify_url = 'https://accounts.google.com/v3/signin/continue?plt=MANUAL_REFRESH_LINK'
        fixture.usage_eligibility_url[2] = manual_verify_url
        await second.get_by_role('button', name='用量', exact=True).click()
        await expect(notice).to_be_visible()
        await expect(notice.locator('[data-agy-validation-link]')).to_have_attribute('href', manual_verify_url)
        await expect(second.locator('.agy-account-usage')).not_to_contain_text('service unavailable:')
        del fixture.usage_eligibility_url[2]
        del old_data['platform_quota']
        await page.reload()
        await expect(second.locator('[data-agy-eligibility-notice]')).to_have_count(0)
        # 同一账号先尝试自动恢复，之后独立区分人工核对和明确要求重授权。
        for recovery, label in [('retrying', '正在恢复凭据'), ('needs_check', '凭据需核对'),
                ('reauthorization_required', '需要重新授权')]:
            fixture.accounts[1]['credential_state'] = {'phase': 'reconcile', 'generation': 2,
                'recovery_status': recovery, 'first_failure': 'identity_check'}
            await page.reload()
            await expect(second.get_by_role('status').filter(has_text=label)).to_contain_text('首次失败阶段 核对账号身份')
            await expect(first.get_by_text('首次失败阶段', exact=False)).to_have_count(0)
        await verify_kernels(page, fixture, first, second)
        # 上游有四个窗口而网关账本缺失时，页面只提示一次。
        fixture.kernels[1]['current'] = fixture.kernel_identity('1.5.20-v2')
        fixture.accounts[1]['usage_data']['platform_quota'] = copy.deepcopy(fixture.accounts[0]['usage_data']['platform_quota'])
        fixture.accounts[1]['v3_scheduling'] = copy.deepcopy(fixture.accounts[0]['v3_scheduling'])
        del fixture.accounts[1]['v3_scheduling']['groups']['gemini']
        await page.reload()
        await expect(second.locator('.agy-quota-window')).to_have_count(4)
        await expect(second.locator('.usage-stats')).to_have_count(0)
        await expect(second.get_by_text('统计待更新', exact=True)).to_have_count(1)
        await expect(second.locator('.account-score-group-row')).to_have_text(['Claude/GPT61.5'])
        await verify_routing_geometry(page, first)
        await page.set_viewport_size({'width':390,'height':844})
        await first.get_by_role('button',name='编辑',exact=True).click()
        assert await dialog.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
        await expect(switch).to_be_checked()
        await expect(policy).to_contain_text('保留客户端扩展上下文')
        await expect(dialog).to_contain_text('V2 新会话使用 AGY 原生系统提示词')
        await expect(summary).to_contain_text('已开启 1/3')
        await summary.click()
        await expect(identity).not_to_be_checked()
        await expect(attribution).to_be_checked()
        await expect(budget).not_to_be_checked()
        assert await items.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
        await items.screenshot(path=str(ROOT/'.trellis/.runtime/agy-extension-items-390.png'))
        await expect(compact).to_have_value('800K')
        await compact.scroll_into_view_if_needed()
        box = await compact.bounding_box()
        assert box and box['x'] >= 0 and box['x'] + box['width'] <= 390, box
        output = ROOT/'.trellis/.runtime/agy-account-ui-390.png'
        output.parent.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(output))
        assert not errors,errors
        print(json.dumps({'passed':True,'platform_filter':True,'independent_switches':True,'draft_survives_poll':True,'late_native_session_cancelled':True,
            'reauth_original_account':True,'kernel_selection':True,'four_group_cost_windows':True,'usage_limits_saved':True,
            'auto_compact_saved':True,'group_switch_keeps_shared_routes':True,'eligibility_notice_and_filter':True,'routing_widths':[390,1440,1680],'schemes':['light','dark'],
            'mobile_390':True,'client_extension_switches':3,'model_submissions':0},ensure_ascii=False))
        await browser.close()


if __name__=='__main__':
    asyncio.run(main())
