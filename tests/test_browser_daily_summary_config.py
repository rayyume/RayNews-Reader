"""Browser plugin not available: exercise the admin digest form in Chromium."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
USER = {'id':7, 'role':'admin', 'nickname':'Admin', 'email':'admin@example.test'}


@pytest.fixture
def browser():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        yield browser
        browser.close()


def setup_page(browser, width):
    context = browser.new_context(viewport={'width':width,'height':900}, service_workers='block',
                                  timezone_id='America/Los_Angeles', locale='zh-CN', color_scheme='dark')
    context.add_init_script("localStorage.setItem('raynews_token','mock');localStorage.setItem('raynews_user',JSON.stringify(%s));" % json.dumps(USER))
    state = {'config':{'enabled':True, 'generate_at':'08:45', 'timezone':'Pacific/Auckland',
                       'delivery_method':'both', 'email_configured':False},
             'saved':[], 'failure':False, 'hold':False, 'pending':[]}
    def route(r):
        path = urlsplit(r.request.url).path
        if path in ('/','/index.html'):
            r.fulfill(body=(ROOT/'frontend/index.html').read_text(), content_type='text/html');return
        asset = ROOT/'frontend'/path.lstrip('/')
        if path.endswith(('.png','.ico')) and asset.is_file():
            r.fulfill(body=asset.read_bytes(),content_type='image/png');return
        data = {}
        if path == '/auth/me':data = {'user':USER}
        elif path == '/settings':
            data = {'access':{'permissions':{'daily_digest':True},'services':{},'view_daily_digest':True},
                    'notification_config':{},'theme_preference':'dark'}
        elif path == '/api/news':data = {'items':[],'total':0,'total_pages':1}
        elif path in ('/sources','/api/sources'):
            data = {'sources':[], 'categories':[], 'category_definitions':state.get('template', [])}
        elif path == '/sources/categories':
            state['template'] = r.request.post_data_json['categories']
            state['config']['weights_ready'] = True
            data = {'ok':True}
        elif path == '/notifications':data = {'items':[],'unread':0}
        elif path == '/auth/users':data = {'users':[USER]}
        elif path == '/admin/daily-digest/events':
            assert r.request.headers['authorization'] == 'Bearer mock'
            data = state.get('review', {})
        elif path == '/admin/daily-summary-config':
            assert r.request.headers['authorization'] == 'Bearer mock'
            if r.request.method == 'PUT':
                if state['failure']:
                    r.fulfill(status=400,json={'error':'保存失败，请稍后重试'});return
                state['saved'].append(r.request.post_data_json)
                state['config'].update(r.request.post_data_json)
            elif state['hold']:
                state['pending'].append(r);return
            data = state['config']
        elif path == '/ai/daily-summary/regenerate':
            assert r.request.method == 'POST' and r.request.headers['authorization'] == 'Bearer mock'
            if state['failure']:
                r.fulfill(status=502, json={'error':'AI 生成失败'});return
            data = {'date':'2026-12-27','status':'completed','inapp':{'status':'ok','recipients':3},
                    'email':{'status':'ok','pending':2,'sent':2}}
        elif path == '/ai/daily-summary/today':
            data = {'status':'scheduled' if state['config']['enabled'] else 'server_disabled',
                    'generate_at':state['config']['generate_at'], 'timezone':state['config']['timezone']}
        elif path == '/ai/result-updates':data = {'items':[],'cursor':'test|0','has_more':False}
        r.fulfill(json=data)
    context.route('**/*', route)
    page = context.new_page()
    errors, logs = [], []
    page.on('pageerror',lambda error:errors.append(str(error)))
    page.on('console',lambda message:logs.append(message.text) if message.type in {'warning','error'} else None)
    page.goto('http://raynews.test/')
    page.wait_for_function('userAutoSettings?.view_daily_digest && dailySummaryState.timezone')
    return context,page,state,errors,logs


def open_config(page):
    page.evaluate("openAdminSettings();switchAdminTab('ai');switchAdminAiTab('digest')")
    expect(page.locator('#adminDigestSave')).to_be_enabled()


@pytest.mark.parametrize('width', [390, 1280])
def test_digest_admin_explains_crowded_review_and_handles_previous_editions(browser, width):
    context,page,state,errors,logs = setup_page(browser,width)
    try:
        state['review'] = {'date':'2026-12-28', 'stats':{
            'semantic_review':{'state':'complete','reviewed_pairs':32,'candidate_pairs':32, 'cross_checks':6,
                               'requests':4,'retries':1,'elapsed_ms':12345,'blocked_merges':13,'unsupported_pairs':5},
            'editorial_review':[{'scope':'focus','candidates':9,'merges':8,'refocused':1,'state':'complete'},
                                {'scope':'edition','merges':0,'state':'complete'},
                                {'scope':'excerpt','candidates':2,'merges':1,'state':'complete'}]}}
        open_config(page)
        result = page.locator('#adminDigestReview')
        expect(result).to_contain_text('热点复核 9 条，归并后 1 条')
        expect(result).to_contain_text('补核 6 对')
        expect(result).to_contain_text('成对复核 AI 请求 4 次（含重试 1 次）')
        expect(result).to_contain_text('成对复核耗时 12.3 秒')
        expect(result).to_contain_text('拦截合并 13 次（其中原文依据不足 5 对）')
        expect(result).to_contain_text('综合简讯另列 1 条')
        expect(result).to_contain_text('简讯并入完整报道')
        assert result.evaluate('e => e.scrollWidth <= e.clientWidth + 1')
        stats = state['review']['stats']
        stats['semantic_review'].update(requests=0, retries=0, elapsed_ms=8, blocked_merges=0, unsupported_pairs=0)
        page.evaluate('loadDailyDigestReview()')
        expect(result).to_contain_text('成对复核 AI 请求 0 次')
        expect(result).not_to_contain_text('含重试')
        expect(result).to_contain_text('成对复核耗时 8 毫秒')
        expect(result).to_contain_text('拦截合并 0 次（其中原文依据不足 0 对）')
        stats['semantic_review'] = {'state':'partial','reviewed_pairs':3,'candidate_pairs':4,'blocked_merges':1}
        state['review']['stats']['editorial_review'] = [{'state':'failed'}]
        page.evaluate('loadDailyDigestReview()')
        expect(result).to_contain_text('整版复核未完成')
        expect(result).to_contain_text('部分复核（3/4 对）')
        expect(result).to_contain_text('拦截合并 1 次')
        for missing in ('AI 请求', '耗时', '原文依据不足', 'undefined', 'NaN'):
            expect(result).not_to_contain_text(missing)
        expect(result).not_to_contain_text('热点复核')
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize('width',[390,1280])
def test_admin_can_save_all_delivery_modes_time_and_master_switch(browser,width,tmp_path):
    context,page,state,errors,logs = setup_page(browser,width)
    try:
        assert page.title() == 'RayNews' and urlsplit(page.url).netloc == 'raynews.test'
        open_config(page)
        expect(page.locator('#adminDigestEnabled')).to_be_checked()
        expect(page.locator('#adminDigestTime')).to_have_value('08:45')
        expect(page.locator('#adminDigestTimezone')).to_have_text('Pacific/Auckland')
        expect(page.locator('#adminDigestEmailHint')).to_be_visible()
        for method in ('inapp','email','both'):
            page.locator('#adminDigestDelivery').select_option(method)
            page.locator('#adminDigestTime').fill('06:35')
            page.locator('#adminDigestSave').click()
            expect(page.locator('#adminDigestStatus')).to_have_text('每日总结设置已保存。')
            assert state['saved'][-1] == {'enabled':True,'generate_at':'06:35','delivery_method':method}
            if method == 'inapp':expect(page.locator('#adminDigestEmailHint')).to_be_hidden()
            else:expect(page.locator('#adminDigestEmailHint')).to_be_visible()
        page.locator('#adminDigestEnabled').uncheck()
        page.locator('#adminDigestSave').click()
        expect(page.locator('#adminDigestStatus')).to_have_text('每日总结设置已保存。')
        assert state['saved'][-1]['enabled'] is False
        page.evaluate('closeAdminSettings()')
        page.locator('#dailySummaryBtn').click()
        expect(page.locator('#dailySummaryBody')).to_contain_text('服务器已暂停每日总结')
        page.evaluate('closeDailySummary()')
        open_config(page)
        expect(page.locator('#adminDigestEnabled')).not_to_be_checked()
        expect(page.locator('#adminDigestTime')).to_have_value('06:35')
        expect(page.locator('#adminDigestDelivery')).to_have_value('both')
        page.locator('#adminDigestEnabled').check()
        page.locator('#adminDigestSave').click()
        expect(page.locator('#adminDigestStatus')).to_have_text('每日总结设置已保存。')
        screenshot_dir = Path(os.environ.get('RAYNEWS_QA_SCREENSHOT_DIR',str(tmp_path)))
        screenshot_dir.mkdir(parents=True,exist_ok=True)
        page.screenshot(path=str(screenshot_dir/f'admin-digest-{width}.png'),animations='disabled')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.evaluate('closeAdminSettings()')
        page.locator('#dailySummaryBtn').click()
        expect(page.locator('#dailySummaryBody')).to_contain_text('06:35（Pacific/Auckland）')
        expect(page.locator('#dailySummaryBody')).not_to_contain_text('北京时间')
        assert page.evaluate("formatDailySummaryTime('2026-10-21 00:00:00')") == '13:00'
        assert errors == [] and logs == []
    finally:context.close()


def test_failed_save_keeps_edits_and_allows_retry(browser):
    context,page,state,errors,logs = setup_page(browser,390)
    try:
        open_config(page)
        page.locator('#adminDigestTime').fill('23:59')
        page.locator('#adminDigestDelivery').select_option('email')
        state['failure'] = True
        page.locator('#adminDigestSave').click()
        expect(page.locator('#adminDigestStatus')).to_have_text('保存失败，请稍后重试')
        expect(page.locator('#adminDigestSave')).to_be_enabled()
        expect(page.locator('#adminDigestTime')).to_have_value('23:59')
        assert state['saved'] == []
        state['failure'] = False
        page.locator('#adminDigestSave').click()
        expect(page.locator('#adminDigestStatus')).to_have_text('每日总结设置已保存。')
        assert state['saved'] == [{'enabled':True,'generate_at':'23:59','delivery_method':'email'}]
        assert errors == []
        assert all('400 (Bad Request)' in message for message in logs)
    finally:context.close()


def test_delayed_configuration_does_not_apply_after_logout(browser):
    context,page,state,errors,_ = setup_page(browser,390)
    try:
        state['hold'] = True
        page.evaluate("openAdminSettings();switchAdminTab('ai');switchAdminAiTab('digest')")
        for _ in range(500):
            if state['pending']:break
            page.wait_for_timeout(10)
        assert state['pending']
        expect(page.locator('#adminDigestSave')).to_be_disabled()
        page.evaluate('logout()')
        for pending in state['pending']:pending.fulfill(json=state['config'])
        expect(page.locator('#adminDigestTimezone')).to_have_text('读取中…')
        expect(page.locator('#adminDigestSave')).to_be_disabled()
        assert errors == []
    finally:context.close()


def test_admin_regenerate_shows_delivery_and_ai_errors(browser):
    context,page,state,errors,_ = setup_page(browser,390)
    try:
        open_config(page)
        page.on('dialog', lambda dialog: dialog.accept())
        button = page.locator('#adminDigestRegenerate')
        status = page.locator('#adminDigestGenerationStatus')
        button.click()
        expect(status).to_contain_text('邮件发送成功 2/2')
        state['failure'] = True
        button.click()
        expect(status).to_have_text('AI 生成失败')
        expect(button).to_be_enabled()
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize('width', [390, 1280])
def test_source_template_and_digest_activation(browser, width):
    context, page, state, errors, _ = setup_page(browser, width)
    try:
        state['config'].update(weights_ready=False, enabled=False)
        state['template'] = [{'category':name,'label':name,'enabled':1,'sort_order':i,'digest_weight':0}
                             for i, name in enumerate(['航天','商业'])]
        open_config(page)
        page.locator('#adminDigestEnabled').click()
        expect(page.locator('#adminDigestEnabled')).not_to_be_checked()
        expect(page.locator('#adminDigestStatus')).to_contain_text('订阅源')
        page.evaluate("switchAdminTab('sources')")
        button = page.locator('#saveCategoryTemplate')
        expect(page.locator('#sourceWeightTotal')).to_contain_text('还需分配 100%')
        expect(button).to_be_disabled()
        answers = iter(['Science', '科学'])
        page.on('dialog', lambda dialog: dialog.accept(next(answers)))
        page.get_by_text('新增分类', exact=True).click()
        page.get_by_label('科学日报权重').fill('10')
        expect(page.locator('#sourceWeightTotal')).to_contain_text('还需分配 90%')
        page.get_by_text('均分权重', exact=True).click()
        expect(page.get_by_label('航天日报权重')).to_have_value('34')
        expect(page.get_by_label('科学日报权重')).to_have_value('33')
        page.get_by_label('科学日报权重').fill('34')
        expect(button).to_be_disabled()
        page.get_by_label('科学日报权重').fill('33')
        button.click()
        expect(page.locator('#categoryTemplateStatus')).to_contain_text('已保存')
        assert [item['digest_weight'] for item in state['template']] == [34,33,33]
        page.evaluate("switchAdminTab('ai');switchAdminAiTab('digest')")
        expect(page.locator('#adminDigestEnabled')).to_be_enabled()
        page.locator('#adminDigestEnabled').check()
        assert not errors
    finally:
        context.close()
