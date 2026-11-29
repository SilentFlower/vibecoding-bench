"""验证其余管理页面的真实草稿、筛选与定稿样式，使用本地合成接口。"""
import asyncio
import json
from urllib.parse import urlsplit,parse_qs
from playwright.async_api import async_playwright,expect
from verify_tokens_design import TokenDesignFixture
from verify_environment_ui import ROOT,BASE


class RemainingPagesFixture(TokenDesignFixture):
    """保留设置及诊断查询回执，支持保存期间继续编辑。"""
    def __init__(self):
        """初始化合成字段及读取记录。@return 无。"""
        super().__init__()
        self.settings={'tui_v2_pressure_reclaim_secs':'60',
                       'intercept_auto_mode_classifier_stage1_mode':'mock_allow',
                       'intercept_auto_mode_classifier_stage2_mode':'mock_allow'}
        self.settings_gate=None
        self.settings_started=asyncio.Event()
        self.diagnostic_queries=[]
        self.attempt_context={'kernel':'tui_v2','tui_body_source':'interactive_cli'}
        self.preprocessing=None
        self.has_attempt=True
        self.attempt_outcome='success'
        self.attempt_status=200
        self.attempt_count=2
        self.confirmed_model_responses=None

    async def route(self,route):
        """模拟管理配置与诊断。@param route 请求。@return 无。"""
        request=route.request;parsed=urlsplit(request.url)
        if parsed.path=='/runtime/api/environments' and request.method=='GET':
            return await self.respond(route,self.rows)
        if parsed.path=='/admin/settings':
            if request.method=='PUT':
                body=request.post_data_json;self.writes.append({'path':parsed.path,'body':body});self.settings_started.set()
                if self.settings_gate:await self.settings_gate.wait()
                self.settings.update(body)
            return await self.respond(route,self.settings)
        if parsed.path.startswith('/admin/request-diagnostics'):
            query=parse_qs(parsed.query)
            status=422 if self.attempt_outcome=='local_rejected' else self.attempt_status
            attempt={'status_code':status,'outcome':self.attempt_outcome,'parameters':{'model':'claude-fable-5'},'profile_selection':'native293_cc_prepared','context':self.attempt_context,'first_output_ms':0,'tokens':{'input_tokens':0,'output_tokens':128,'cache_read_tokens':2048}}
            row={'request_id':'11111111-1111-4111-8111-111111111111','started_at':'2026-11-15T00:01:00Z','finished_at':'2026-11-15T00:01:02Z','status_code':status,'account_id':11,'account_name':'主用演示账号','account_email':'primary@example.test','outcome':self.attempt_outcome,'attempt_count':self.attempt_count if self.has_attempt else 0,'log_mode':'debug','context':{'preprocessing':self.preprocessing,'tui_confirmed_model_responses':self.confirmed_model_responses},'last_attempt':attempt if self.has_attempt else None}
            if parsed.path != '/admin/request-diagnostics':
                return await self.respond(route,{'request':row,'attempts':[attempt] if self.has_attempt else []})
            self.diagnostic_queries.append(query)
            items=[] if query.get('outcome') else [row]
            return await self.respond(route,{'items':items,'total':len(items),'health':{},'counts':{'all':53,'errors':7,'processing':2}})
        return await super().route(route)


async def main():
    """核对完整设置字段、分类、搜索、草稿、撤销和请求快捷筛选。@return 无。"""
    out=ROOT/'.deploy/frontend-sidebar-refresh/all-pages';out.mkdir(parents=True,exist_ok=True)
    fixture=RemainingPagesFixture();errors=[]
    async with async_playwright() as p:
        browser=await p.chromium.launch();context=await browser.new_context(viewport={'width':1440,'height':1000});await context.route('**/*',fixture.route);await context.add_init_script("localStorage.setItem('claude-code-gateway_auth','synthetic-only')")
        page=await context.new_page();page.on('pageerror',lambda error:errors.append(str(error)))
        await page.goto(BASE+'/settings');await expect(page.get_by_role('button',name='保存配置',exact=True)).to_be_disabled()
        await page.locator('[name=v3_admission_wait_seconds]').fill('99');await expect(page.locator('.settings-save-bar')).to_contain_text('1 项待保存')
        await page.get_by_role('button',name='模型与缓存',exact=True).click();await page.get_by_role('searchbox',name='搜索系统设置',exact=True).fill('准入等待');await expect(page.locator('[name=v3_admission_wait_seconds]')).to_have_value('99')
        await page.get_by_role('button',name='撤销修改',exact=True).click();await expect(page.locator('[name=v3_admission_wait_seconds]')).to_have_value('120')
        await page.get_by_role('searchbox',name='搜索系统设置',exact=True).fill('')
        await page.get_by_role('button',name='模型与缓存',exact=True).click()
        ttl_options={'缓存 TTL（主会话）':'1 小时','缓存 TTL（子代理）':'5 分钟'}
        for label,choice in ttl_options.items():
            select=page.get_by_role('combobox',name=label,exact=True)
            await expect(select).to_have_text('默认（原生）')
            await select.click()
            await expect(page.get_by_role('option')).to_have_text(['默认（原生）','5 分钟','1 小时'])
            await page.get_by_role('option',name=choice,exact=True).click()
        await page.get_by_role('button',name='预热与拦截',exact=True).click()
        for stage in (1, 2):
            await expect(page.get_by_role('combobox', name=f'Auto Mode · Stage {stage}', exact=True)).to_have_text('本地允许')
        v1=page.locator('section').filter(has=page.get_by_role('heading',name='V1 原生进程回收'))
        v2=page.locator('section').filter(has=page.get_by_role('heading',name='V2 交互进程回收'))
        await expect(v1.locator('[name=native_idle_timeout_secs]')).to_have_value('120')
        await expect(v2).to_contain_text('客户端迟到回执沿原工具轮的有效期处理')
        await v2.locator('[name=tui_v2_pressure_reclaim_secs]').fill('75')
        await page.get_by_role('button',name='会话与调度',exact=True).click();await page.locator('[name=v3_admission_wait_seconds]').fill('99')
        # 页头计数与实际保存字段同步。
        await expect(page.locator('.settings-total')).to_have_text('44 项配置')
        fixture.settings_gate=asyncio.Event();fixture.settings_started.clear();await page.get_by_role('button',name='保存配置',exact=True).click();await asyncio.wait_for(fixture.settings_started.wait(),5);await page.locator('[name=v3_admission_wait_seconds]').fill('98');fixture.settings_gate.set();await expect(page.get_by_role('button',name='保存配置',exact=True)).to_be_enabled();assert fixture.settings['v3_admission_wait_seconds']=='99';await expect(page.locator('[name=v3_admission_wait_seconds]')).to_have_value('98');assert len(fixture.settings)==44;assert all(isinstance(value,str) for value in fixture.settings.values())
        assert fixture.settings['native_idle_timeout_secs']=='120'
        assert fixture.settings['tui_v2_pressure_reclaim_secs']=='75'
        assert fixture.settings['cache_control_ttl_rewrite']=='1h'
        assert fixture.settings['subagent_cache_control_ttl_rewrite']=='5m'
        for stage in (1, 2):
            assert fixture.writes[-1]['body'][f'intercept_auto_mode_classifier_stage{stage}_mode']=='mock_allow'
        await page.get_by_role('button',name='撤销修改',exact=True).click();await expect(page.locator('[name=v3_admission_wait_seconds]')).to_have_value('99')
        await page.locator('[name=v3_admission_wait_seconds]').fill('0');await page.get_by_role('button',name='保存配置',exact=True).click();await expect(page.locator('.setting-error').first).to_be_visible();assert len([write for write in fixture.writes if write['path']=='/admin/settings'])==1
        await page.get_by_role('button',name='撤销修改',exact=True).click()
        await page.get_by_role('searchbox',name='搜索系统设置',exact=True).fill('本地生成子代理进度')
        await expect(page.get_by_role('switch',name='本地生成子代理进度',exact=True)).to_have_count(0)
        assert 'tui_local_agent_summary' not in fixture.settings
        await page.get_by_role('searchbox',name='搜索系统设置',exact=True).fill('')
        await page.get_by_role('button',name='客户端与画像',exact=True).click()
        await expect(page.get_by_role('heading',name='上下文与环境透传',exact=True)).to_have_count(0)
        retired_bootstrap = {
            'bootstrap_model_options_mode': 'configured',
            'bootstrap_additional_model_options': '[{"model":"claude-fable-5"}]',
        }
        assert retired_bootstrap.keys().isdisjoint(fixture.settings)
        # 模拟旧网关仍返回两个键，页面的搜索和保存只使用现行字段。
        fixture.settings.update(retired_bootstrap)
        await page.reload()
        search = page.get_by_role('searchbox', name='搜索系统设置', exact=True)
        for query in ('模型选项模式', '附加模型选项 JSON', *retired_bootstrap):
            await search.fill(query)
            await expect(page.get_by_role('heading', name='没有匹配的配置', exact=True)).to_be_visible()
        await page.reload()
        await page.get_by_role('button',name='模型与缓存',exact=True).click()
        for label,choice in ttl_options.items():
            await expect(page.get_by_role('combobox',name=label,exact=True)).to_have_text(choice)
        for width in [1440,720,390]:
            await page.set_viewport_size({'width':width,'height':1000});assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth');await page.screenshot(path=str(out/f'settings-{width}.png'),full_page=True)
        fixture.settings.pop('tui_v2_pressure_reclaim_secs')
        await page.reload()
        await page.get_by_role('button',name='预热与拦截',exact=True).click()
        await expect(v2.locator('[name=tui_v2_pressure_reclaim_secs]')).to_be_disabled()
        await expect(v2).to_contain_text('当前网关未提供此设置。')
        await v1.locator('[name=native_idle_timeout_secs]').fill('150')
        await page.get_by_role('button',name='保存配置',exact=True).click()
        await expect(page.get_by_role('button',name='保存配置',exact=True)).to_be_disabled()
        assert fixture.writes[-1]['body']['native_idle_timeout_secs']=='150'
        assert 'tui_v2_pressure_reclaim_secs' not in fixture.writes[-1]['body']
        assert retired_bootstrap.keys().isdisjoint(fixture.writes[-1]['body'])
        for key in retired_bootstrap:
            fixture.settings.pop(key)
        await page.set_viewport_size({'width':1440,'height':1000});await page.goto(BASE+'/requests');await expect(page.locator('.request-records')).to_contain_text('claude-fable-5');await expect(page.locator('.request-records')).to_contain_text('0 ms');await expect(page.get_by_role('radio',name='错误 7',exact=True)).to_be_visible();await page.get_by_role('radio',name='错误 7',exact=True).click();await expect(page.locator('.request-empty')).to_be_visible();assert fixture.diagnostic_queries[-1]['outcome']==['errors']
        await page.get_by_role('radio',name='全部 53',exact=True).click();await expect(page.locator('.request-records')).to_contain_text('claude-fable-5');await page.get_by_role('button',name='筛选',exact=True).click();await expect(page.locator('#request-filters')).to_be_visible()
        await expect(page.locator('.request-forwarding')).to_have_text('交互运行时 V2')
        await expect(page.locator('.request-processing')).to_have_text('上游')
        for context, label in [
            ({'kernel':'cc','kernel_version':'2.1.293'},'原生运行时 V1 · 2.1.293'),
            ({'kernel':'agy'},'AGY 原生运行时'),
            (None,'转发方式未观测'),
        ]:
            fixture.attempt_context=context
            await page.reload()
            await expect(page.locator('.request-forwarding')).to_have_text(label)
        fixture.has_attempt=False
        fixture.preprocessing={'policy':'auto_mode_classifier_stage1','action':'local_policy'}
        await page.reload()
        await expect(page.locator('.request-processing')).to_have_text('本地策略 · Auto Mode 第一阶段')
        await page.get_by_role('button',name='详情',exact=True).click()
        await expect(page.get_by_role('tabpanel')).to_contain_text('本地策略 · Auto Mode 第一阶段')
        fixture.preprocessing={'policy':'auto_mode_classifier_stage1','action':'passthrough'}
        await page.reload()
        await expect(page.locator('.request-processing')).to_have_text('透传 · Auto Mode 第一阶段')
        fixture.has_attempt=True
        fixture.attempt_context={'kernel':'tui_v2'}
        fixture.attempt_outcome='local_rejected'
        await page.reload()
        await expect(page.locator('.request-processing')).to_have_text('透传 · Auto Mode 第一阶段')
        fixture.attempt_outcome='success'
        fixture.attempt_context={'kernel':'tui_v2','tui_body_source':'interactive_cli'}
        await page.reload()
        await expect(page.locator('.request-processing')).to_have_text('透传至上游 · Auto Mode 第一阶段')
        fixture.attempt_status=429
        fixture.attempt_outcome='upstream_rejected'
        fixture.confirmed_model_responses=1
        # 历史根计数只可归给唯一尝试。新记录以该次发送取得的模型证据为准。
        for attempts, observed, label in [
            (1, None, '透传至上游'), (2, None, '透传'),
            (1, False, '透传'), (2, True, '透传至上游'),
        ]:
            fixture.attempt_count=attempts
            fixture.attempt_context={'kernel': 'tui_v2'}
            if observed is not None:
                fixture.attempt_context['tui_model_response_received']=observed
            await page.reload()
            await expect(page.locator('.request-processing')).to_have_text(f'{label} · Auto Mode 第一阶段')
        await page.get_by_role('button',name='详情',exact=True).click()
        await expect(page.get_by_role('tabpanel')).to_contain_text('透传至上游 · Auto Mode 第一阶段')
        fixture.preprocessing=None
        await page.reload()
        await expect(page.locator('.request-processing')).to_have_text('上游')
        for width in [1440,720,390]:
            await page.set_viewport_size({'width':width,'height':1000});assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth');await page.screenshot(path=str(out/f'requests-{width}.png'),full_page=True)
        assert not errors,errors
        (out/'verification.json').write_text(json.dumps({'passed':True,'settings_keys':sorted(fixture.settings),'errors':errors,'queries':fixture.diagnostic_queries},ensure_ascii=False,indent=2));await browser.close();print('系统设置与请求列表交互验证通过')


if __name__=='__main__':asyncio.run(main())
