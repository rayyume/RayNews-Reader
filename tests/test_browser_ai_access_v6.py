"""Browser plugin not available: exercise the real page with Playwright Chromium."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright, expect

ASSETS = Path(__file__).resolve().parents[1] / 'frontend'
HTML = (ASSETS / 'index.html').read_text().replace('{{FULL_BUILD_VERSION}}','v6.0.0-beta.1-local')


@pytest.mark.parametrize('viewport', [{'width':1280,'height':800}, {'width':390,'height':844}])
def test_user_menus_grants_and_server_results(viewport, tmp_path):
    from ai_access import SERVICES, PREFERENCES
    grants = dict.fromkeys(SERVICES, False)
    stored = dict.fromkeys(PREFERENCES, False)
    calls=[]
    user={'id':7,'role':'user','nickname':'Reader','email':'reader@example.test'}
    def access():
        return {'permissions':grants.copy(),'services':{key:key!='tts' for key in SERVICES},**{key:stored[key] and grants[value] and value!='tts' for key,value in PREFERENCES.items()}}
    def route(r):
        request=r.request;path=urlsplit(request.url).path;calls.append((request.method,path))
        data={}
        if (ASSETS/path.lstrip('/')).is_file() and path.endswith(('.png','.ico')):
            r.fulfill(body=(ASSETS/path.lstrip('/')).read_bytes(),content_type='image/png');return
        if path in ('/','/index.html'):
            r.fulfill(body=HTML,content_type='text/html');return
        if path=='/auth/me':data={'user':user}
        elif path=='/settings':
            if request.method=='PUT': stored.update(request.post_data_json)
            data={**stored,'access':access(),'theme_preference':'system','notification_config':{},'daily_summary_enabled':False,'daily_summary_inapp_enabled':True}
        elif path=='/api/news':data={'items':[{'id':1,'title':'Original headline','source':'Example','body_html':'<p>Original body</p>','timestamp':1792065600}],'total':1,'page':1,'size':30}
        elif path=='/api/news/1':data={'id':1,'title':'Original headline','source':'Example','body_html':'<p>Original body</p>'}
        elif path=='/ai/results':data={'items':{'1':{'title_translation':'完整译名','title_summary':'Short original','translated_title_summary':'简写译名'}},'access':access()}
        elif path=='/ai/result/1':data={'summary':'Server summary','translation':json.dumps({'html':'<p>Server translation</p>'}),'access':access()}
        elif path=='/ai/result-updates':data={'items':[],'cursor':'test|0','has_more':False,'access':access()}
        elif path=='/ai/translation-updates':data={'items':[],'cursor':'2026-10-19 00:00:00.000|0'}
        elif path in ('/sources','/api/sources'):data={'sources':[],'categories':[]}
        elif path=='/notifications':data={'items':[],'unread':0}
        elif path.startswith('/ai/daily-summary'):data={'status':'scheduled'}
        elif path.endswith('/status'):data={'status':'idle'}
        r.fulfill(json=data)
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        context=browser.new_context(viewport=viewport,service_workers='block')
        context.add_init_script("localStorage.setItem('raynews_token','mock');localStorage.setItem('raynews_user',JSON.stringify(%s));" % json.dumps(user))
        context.route('**/*',route)
        page=context.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)));page.on('console',lambda message:errors.append(message.text) if message.type=='error' else None)
        page.goto('http://raynews.test/')
        page.wait_for_function('userAutoSettings?.permissions && news.length===1')
        assert 'RayNews' in page.title()
        page.evaluate('openSettings()')
        expect(page.locator('#settingsBody .settings-tabs button')).to_have_text(['账号','通知','主题','AI 功能'])
        page.get_by_role('button',name='AI 功能',exact=True).click()
        expect(page.locator('#aiEndpoint')).to_have_count(0)
        page.locator('#view_summary').click()
        expect(page.locator('#settingsStatus')).to_contain_text('无权限，请联系管理员')
        expect(page.locator('#view_summary')).to_have_attribute('aria-pressed','false')
        expect(page.locator('#view_summary')).to_have_text('已关闭')
        grants['summary']=True;grants['translation']=True;grants['tts']=True
        page.evaluate('loadAIFunctions()')
        expect(page.locator('#view_summaryState')).to_have_text('已授权')
        page.locator('#view_summary').click()
        expect(page.locator('#view_summary')).to_have_attribute('aria-pressed','true')
        expect(page.locator('#view_summary')).to_have_text('已开启')
        expect(page.locator('#view_summary')).to_be_enabled()
        page.locator('#view_summary').click()
        expect(page.locator('#view_summary')).to_have_text('已关闭')
        expect(page.locator('#view_summary')).to_be_enabled()
        page.locator('#view_summary').click()
        expect(page.locator('#view_summary')).to_have_attribute('aria-pressed','true')
        page.locator('#view_tts').click()
        expect(page.locator('#settingsStatus')).to_contain_text('语音服务暂未开放')
        expect(page.locator('#view_tts')).to_have_attribute('aria-pressed','false')
        expect(page.locator('#view_tts')).to_have_text('已关闭')
        expect(page.locator('#settingsTabAi input[type=checkbox]')).to_have_count(0)
        expect(page.locator('#view_title_shorteningState')).to_have_css('color','rgb(183, 40, 48)')
        expect(page.locator('#view_summaryState')).to_have_css('color','rgb(36, 108, 72)')
        if os.environ.get('RAYNEWS_QA_SCREENSHOT_DIR'):
            page.screenshot(path=str(Path(os.environ['RAYNEWS_QA_SCREENSHOT_DIR']) / f'user-ai-{viewport["width"]}.png'))
        page.evaluate('closeAISettings()')
        page.locator('#list .item[data-id="1"]').click()
        expect(page.locator('#articleBody')).to_contain_text('Original body')
        expect(page.locator('#aiSummaryTop')).to_contain_text('Server summary')
        grants['summary']=False;stored['view_summary']=False
        page.evaluate('loadUserSettings()')
        expect(page.locator('#aiSummaryTop')).to_have_count(0)
        assert not any(path in ('/ai/chat','/ai/config','/ai/config/client','/ai/test-connection') or (method=='POST' and path.startswith('/ai/result/')) for method,path in calls)
        assert errors==[]
        browser.close()


def test_admin_grouped_menus_and_grant_controls():
    from ai_access import SERVICES,PREFERENCES
    admin={'id':1,'role':'admin','nickname':'Admin','email':'admin@example.test'}
    with sync_playwright() as pw:
        browser=pw.chromium.launch();context=browser.new_context(service_workers='block')
        context.add_init_script("localStorage.setItem('raynews_token','mock');localStorage.setItem('raynews_user',JSON.stringify(%s));" % json.dumps(admin))
        writes=[]
        codes=[]
        email="reader.o'brien+long-address@regional.example.test"
        def route(r):
            path=urlsplit(r.request.url).path
            if (ASSETS/path.lstrip('/')).is_file() and path.endswith(('.png','.ico')):
                r.fulfill(body=(ASSETS/path.lstrip('/')).read_bytes(),content_type='image/png');return
            if path in ('/','/index.html'):r.fulfill(body=HTML,content_type='text/html');return
            data={}
            if path=='/auth/invitation-codes':
                if r.request.method=='POST':
                    count = r.request.post_data_json['count']
                    assert count == 2
                    codes.extend([{'id':i,'code':f'{i:016X}','created_at':'2026-01-01 00:00:00'} for i in (21,22)])
                    r.fulfill(status=201,json={'codes':[row['code'] for row in codes]})
                else:
                    r.fulfill(json={'codes':codes})
                return
            if path=='/auth/pending-invitations/22' and r.request.method=='DELETE':
                codes.clear()
                r.fulfill(json={'ok':True})
                return
            if r.request.method in ('PUT','DELETE'):
                writes.append((r.request.method,path,r.request.post_data))
                r.fulfill(json={'ok':True});return
            if path=='/auth/me':data={'user':admin}
            elif path=='/settings':data={'access':{'permissions':dict.fromkeys(SERVICES,True),'services':{key:key!='tts' for key in SERVICES},**dict.fromkeys(PREFERENCES,False)}}
            elif path=='/admin/ai-generation':data={'auto_summary_enabled':True,'auto_title_summary_enabled':False,'auto_translate_title':False,'auto_translate_content':True}
            elif path=='/auth/users':data={'users':[{**admin,'ai_permissions':dict.fromkeys(SERVICES,True)},{'id':2,'role':'user','email':email,'nickname':'测试读者','created_at':'2026-01-01 00:00:00','last_seen_at':'2026-01-03 03:00:00','ai_permissions':dict.fromkeys(SERVICES,False)}],'total':2}
            elif path=='/auth/pending-invitations':data={'invitations':[{'email':email,'code':'INV-1234','id':9}]}
            elif path=='/api/news':data={'items':[],'total':0}
            elif path=='/notifications':data={'items':[],'unread':0}
            elif path=='/ai/result-updates':data={'items':[],'cursor':'test|0','has_more':False}
            r.fulfill(json=data)
        context.route('**/*',route);page=context.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)));page.on('console',lambda message:errors.append(message.text) if message.type=='error' else None)
        page.goto('http://raynews.test/');page.wait_for_function('userAutoSettings?.permissions')
        page.evaluate('openAdminSettings()')
        expect(page.locator('#adminSettingsBody > .settings-tabs button')).to_have_text(['用户管理','AI 服务','订阅源','通知发布','系统维护'])
        expect(page.locator('#adminBody input[type=checkbox]')).to_have_count(10)
        expect(page.locator('#adminBody input[disabled]')).to_have_count(5)
        if os.environ.get('RAYNEWS_QA_SCREENSHOT_DIR'):
            expect(page.locator('#adminSettingsOverlay')).to_have_css('opacity','1')
            page.screenshot(path=str(Path(os.environ['RAYNEWS_QA_SCREENSHOT_DIR']) / 'admin-ai-grants.png'))
        own,reader=page.locator('#adminBody .member-card').all()
        expect(own.locator('select,button')).to_have_count(0)
        expect(own.locator('.admin-role-badge')).to_have_text('管理员')
        expect(reader).to_contain_text(email)
        expect(reader).to_contain_text('2026-01-03 11:00')
        panel=page.locator('.invite-codes')
        page.evaluate("Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{window.copied=text}}})")
        panel.locator('summary').click()
        expect(panel).to_contain_text('暂无未使用的邀请码')
        panel.get_by_label('生成数量').fill('2')
        generate=panel.get_by_role('button',name='生成邀请码')
        status=page.locator('#adminSettingsStatus')
        unknown='无法确认生成结果，请刷新列表后再试'
        for http_status,body,expected in [
            (400,{'error':'生成数量必须是 1 到 100 之间的整数'},'生成数量必须是 1 到 100 之间的整数'),
            (401,{'error':'unauthorized'},'登录已失效，请重新登录'),
            (403,{'error':'forbidden'},'无权限执行此操作'),
            (503,{'code':'invitation_code_collision','error':'邀请码生成冲突，本批未生成，请重试'},'邀请码生成冲突，本批未生成，请重试'),
            (503,{'error':'gateway unavailable'},unknown),
            (None,None,unknown),
        ]:
            page.evaluate("""([status,body])=>{
                const original=window.fetch
                window.fetch=async (url,options)=>{
                    if(url!=='/auth/invitation-codes'||options?.method!=='POST') return original(url,options)
                    window.fetch=original
                    if(!status) throw new TypeError('Failed to fetch')
                    return new Response(JSON.stringify(body),{status})
                }
            }""",[http_status,body])
            generate.click()
            expect(status).to_have_text(expected)
            expect(generate).to_be_enabled()
            status.locator('button').click()
            expect(status).to_be_hidden()
        generate.click()
        expect(panel.locator('code')).to_have_count(2)
        page.set_viewport_size({'width':320,'height':750})
        assert panel.evaluate('el=>el.scrollWidth<=el.clientWidth')
        expect(status).to_have_text('已生成 2 个邀请码')
        assert status.evaluate('''el=>{
            const box=el.getBoundingClientRect(), panel=el.closest('.ai-panel').getBoundingClientRect()
            return box.width < panel.width * .8 && Math.abs(box.left+box.right-panel.left-panel.right)<2
        }''')
        before=panel.bounding_box()['y']
        status.locator('button').click()
        expect(status).to_be_hidden()
        assert panel.bounding_box()['y']==before
        page.evaluate("showSettingsStatus('请求失败 '+ 'x'.repeat(100), 'err')")
        assert status.evaluate('''el=>{
            const text=el.querySelector('span')
            return text.scrollWidth<=text.clientWidth && el.offsetWidth<el.closest('.ai-panel').clientWidth
        }''')
        status.locator('button').click()
        panel.get_by_text('复制本批').click()
        assert page.evaluate('window.copied').splitlines()==[row['code'] for row in codes]
        panel.get_by_role('button',name='复制',exact=True).first.click()
        assert page.evaluate('window.copied')==codes[0]['code']
        codes.pop(0)
        panel.get_by_label('刷新未使用邀请码').click()
        expect(panel.locator('code')).to_have_count(1)
        panel.get_by_text('复制本批').click()
        assert page.evaluate('window.copied')==codes[0]['code']
        page.once('dialog',lambda d:d.accept())
        panel.get_by_role('button',name='撤销',exact=True).click()
        expect(panel).to_contain_text('暂无未使用的邀请码')
        expect(panel.get_by_text('复制本批')).to_be_hidden()
        panel.locator('summary').click()
        invites=page.locator('.member-invites:not(.invite-codes)')
        invites.locator('summary').click()
        expect(invites.locator('code')).to_have_text('INV-1234')
        for width in (1280,390,320):
            page.set_viewport_size({'width':width,'height':810})
            assert page.locator('#adminBody').evaluate("""root => [root, ...root.querySelectorAll('*')]
                .every(el => !el.clientWidth || el.scrollWidth <= el.clientWidth + 1)""")
            assert page.locator('#adminSettingsBody > .settings-tabs').evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.once('dialog',lambda d:d.dismiss())
        invites.get_by_role('button',name='撤销邀请').click()
        page.once('dialog',lambda d:d.dismiss())
        reader.get_by_role('button',name='删除用户',exact=False).click()
        assert writes==[]
        search=page.get_by_role('searchbox',name='搜索昵称或邮箱')
        search.fill('  读者 ')
        expect(own).to_be_hidden()
        expect(reader).to_be_visible()
        expect(page.locator('.member-search output')).to_have_text('1 / 2')
        search.fill('不存在的名字')
        expect(page.get_by_text('没有匹配的用户')).to_be_visible()
        search.press('Escape')
        expect(search).to_have_value('')
        expect(own).to_be_visible()
        search.fill("O'BRIEN")
        expect(own).to_be_hidden()
        expect(reader).to_be_visible()
        expect(invites.locator('code')).to_be_visible()
        grant=reader.get_by_role('checkbox',name='标题简写')
        grant.check()
        expect(grant).to_be_enabled()
        assert writes[0][:2]==('PUT','/auth/users/2/ai-permissions')
        assert json.loads(writes[0][2])=={'title_shortening':True}
        with page.expect_response('**/auth/users/2/role'), page.expect_response('**/auth/users'):
            reader.locator('select').select_option('admin')
        assert writes[-1][:2]==('PUT','/auth/users/2/role')
        assert json.loads(writes[-1][2])=={'role':'admin'}
        expect(search).to_have_value("O'BRIEN")
        expect(own).to_be_hidden()
        page.get_by_role('button',name='清空用户搜索').click()
        expect(search).to_be_focused()
        expect(own).to_be_visible()
        expect(reader).to_be_visible()
        page.set_viewport_size({'width':1280,'height':800})
        page.get_by_role('button',name='AI 服务',exact=True).click()
        expect(page.locator('#adminTabAi > .settings-tabs button')).to_have_text(['接口配置','摘要与简写','翻译','每日总结','语音阅读','Podcast'])
        page.set_viewport_size({'width':320,'height':640})
        assert page.locator('#adminTabAi > .settings-tabs').evaluate('el=>el.scrollWidth<=el.clientWidth')
        page.get_by_role('button',name='摘要与简写',exact=True).click()
        summary = page.get_by_role('checkbox',name='自动生成文章摘要')
        title = page.get_by_role('checkbox',name='自动简写过长文章标题')
        expect(summary).to_be_checked()
        expect(title).not_to_be_checked()
        summary.uncheck()
        title.check()
        with page.expect_response('**/admin/ai-generation'):
            page.get_by_role('button',name='保存摘要与简写设置').click()
        assert writes[-1][:2]==('PUT','/admin/ai-generation')
        assert json.loads(writes[-1][2])=={
            'auto_summary_enabled':False, 'auto_title_summary_enabled':True,
            'auto_translate_title':False, 'auto_translate_content':True,
        }
        page.get_by_role('button',name='语音阅读',exact=True).click()
        expect(page.locator('#adminTabTts')).to_contain_text('启用语音阅读服务')
        expect(page.locator('#ttsPassword')).to_have_attribute('type','password')
        page.set_viewport_size({'width':1280,'height':800})
        page.get_by_role('button',name='用户管理',exact=True).click()
        panel.locator('summary').click()
        panel.get_by_label('生成数量').fill('2')
        panel.get_by_role('button',name='生成邀请码').click()
        expect(panel.locator('code')).to_have_count(2)
        page.evaluate('logout()')
        expect(page.locator('#adminSettingsOverlay')).to_have_css('opacity','0')
        expect(page.locator('#adminBody code')).to_have_count(0)
        assert errors==[]
        browser.close()


@pytest.mark.parametrize('viewport', [{'width':1280,'height':800}, {'width':390,'height':844}])
@pytest.mark.parametrize('original', ['Old snapshot', None])
@pytest.mark.parametrize('failure_status', [401, 403])
def test_source_title_survives_ai_toggle_and_logout(viewport, original, failure_status):
    from ai_access import SERVICES, PREFERENCES
    stored = dict.fromkeys(PREFERENCES, False)
    result_request = {'status':200}
    user = {'id':7, 'role':'user', 'nickname':'Reader', 'email':'reader@example.test'}
    article = {'id':1, 'title':'Current source headline', 'original_title':original,
               'title_source':None, 'source':'Example', 'timestamp':1792065600,
               'body_html':'<p>Current source body</p>'}

    def access():
        return {'permissions':dict.fromkeys(SERVICES, True),
                'services':{key:key!='tts' for key in SERVICES}, **stored}

    def route(r):
        path = urlsplit(r.request.url).path
        if path in ('/', '/index.html'):
            r.fulfill(body=HTML, content_type='text/html')
            return
        if (ASSETS/path.lstrip('/')).is_file() and path.endswith(('.png', '.ico')):
            r.fulfill(body=(ASSETS/path.lstrip('/')).read_bytes(), content_type='image/png')
            return
        data = {}
        if path == '/auth/me':
            data = {'user':user}
        elif path == '/settings':
            data = {**stored, 'access':access(), 'theme_preference':'system'}
        elif path == '/api/news':
            data = {'items':[article], 'total':1, 'page':1, 'size':30}
        elif path == '/api/news/1':
            data = article
        elif path == '/ai/result/1':
            if result_request['status'] != 200:
                r.fulfill(status=result_request['status'], json={'error':'Access unavailable'})
                return
            data = {'access':access()}
            if stored['view_title_translation']:
                data['title_translation'] = 'Protected translated headline'
            if stored['view_translation']:
                data['translation'] = json.dumps({'html':'<p>Protected translated body</p>'})
        elif path == '/ai/results':
            data = {'items':{'1':{'title_translation':'Protected translated headline'}}, 'access':access()}
        elif path == '/ai/result-updates':
            data = {'items':[], 'cursor':'epoch|0', 'has_more':False, 'access':access()}
        elif path == '/ai/translation-updates':
            data = {'items':[], 'cursor':'2026-10-19 00:00:00.000|0'}
        elif path in ('/sources', '/api/sources'):
            data = {'sources':[], 'categories':[]}
        elif path == '/notifications':
            data = {'items':[], 'unread':0}
        r.fulfill(json=data)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport=viewport, service_workers='block')
        context.add_init_script("localStorage.setItem('raynews_token','mock');localStorage.setItem('raynews_user',JSON.stringify(%s));" % json.dumps(user))
        context.route('**/*', route)
        page = context.new_page()
        errors = []
        console_errors = []
        page.on('pageerror', lambda error:errors.append(str(error)))
        page.on('console', lambda message:console_errors.append((message.text, message.location)) if message.type=='error' else None)
        try:
            page.goto('http://raynews.test/')
            assert page.url == 'http://raynews.test/'
            assert 'RayNews' in page.title()
            page.wait_for_function('userAutoSettings?.permissions && news.length===1')
            expect(page.locator('#list .item-title')).to_have_text('Current source headline')
            page.locator('#list .item[data-id="1"]').click()
            expect(page.locator('#overlay')).to_have_css('transform', 'none')
            expect(page.locator('#articleWrap h1')).to_have_text('Current source headline')
            expect(page.locator('#articleBody')).to_contain_text('Current source body')
            for _ in range(2):
                stored.update(view_title_translation=True, view_translation=True)
                page.evaluate('loadUserSettings()')
                expect(page.locator('#articleWrap h1')).to_have_text('Protected translated headline')
                expect(page.locator('#articleBody')).to_have_text('Protected translated body')
                if _ == 0:
                    stored.update(view_title_translation=False, view_translation=False)
                    page.evaluate('loadUserSettings()')
                else:
                    result_request['status'] = failure_status
                    page.evaluate('autoDisplaySummary(1)')
                    expect(page.locator('#articleWrap h1')).to_have_text('Current source headline')
                    expect(page.locator('#articleBody')).to_contain_text('Current source body')
                    assert not page.evaluate('userAutoSettings.view_title_translation || userAutoSettings.view_translation')
                    result_request['status'] = 200
                    page.evaluate('loadUserSettings()')
                    expect(page.locator('#articleWrap h1')).to_have_text('Protected translated headline')
                    if original is None:
                        # Deep-linked article metadata can leave the memory cache
                        # before logout; its saved source title must remain usable.
                        page.evaluate('articleBodyCache={}; news=[]; searchItems=[]; sourceArticlesState.items=[]')
                    page.evaluate('logout()')
                expect(page.locator('#articleWrap h1')).to_have_text('Current source headline')
                expect(page.locator('#articleBody')).to_contain_text('Current source body')
            if original is not None:
                expect(page.locator('#list .item-title')).to_have_text('Current source headline')
            if os.environ.get('RAYNEWS_QA_SCREENSHOT_DIR'):
                page.screenshot(path=str(Path(os.environ['RAYNEWS_QA_SCREENSHOT_DIR']) / f'source-title-{viewport["width"]}-{original is None}.png'))
            assert errors == []
            assert all(
                text.startswith(f'Failed to load resource: the server responded with a status of {failure_status} ')
                and urlsplit(location.get('url', '')).path == '/ai/result/1'
                for text, location in console_errors
            )
        finally:
            context.close()
            browser.close()
