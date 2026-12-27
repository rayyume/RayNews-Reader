"""Browser plugin not available: real Chromium playback with isolated mock APIs."""
import io
import json
import os
import wave
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

ROOT=Path(__file__).resolve().parents[1]
ARTICLES=[{'id':i,'title':title,'source':'科技观察','feed_source':'科技观察','thumb':'',
           'date':'2026-10-20','time':'09:30','timestamp':1792488600+i,
           'body_html':'<p>城市交通正在发生变化。新的技术为市民出行带来更多选择。</p>'*6}
          for i,title in [(1,'城市里的无人驾驶，驶入日常生活'),(2,'第二篇新闻：让城市出行更加便捷')]]


def sample_audio():
    output=io.BytesIO()
    with wave.open(output,'wb') as wav:
        wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(8000)
        wav.writeframes(b'\x00\x00'*8000*60)
    return output.getvalue()


@pytest.fixture
def browser():
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        yield browser
        browser.close()


def setup_page(browser,viewport,theme='dark',role='user',failure=False,articles=None,ai_result=None,preferences=None,
               guest=False,sources=None,sources_available=True,aliases=None):
    context=browser.new_context(viewport=viewport,service_workers='block',color_scheme=theme)
    user={'id':7,'role':role,'nickname':'Reader','email':'reader@example.test'}
    if not guest:
        context.add_init_script("localStorage.setItem('raynews_token','mock');localStorage.setItem('raynews_user',JSON.stringify(%s));localStorage.setItem('raynews_theme','%s');"%(json.dumps(user),theme))
    article_items=articles or ARTICLES
    enabled={'tts':True,'summary':True,**(preferences or {})};calls=[];control={'ready':True,'busy_for_2':False}
    control['ai_result']=ai_result or {'summary':'无人驾驶从试点逐渐走向日常应用。'}
    control['tts_config']={'enabled':False,'endpoint':'','model':'kokoro',
                           'voice':'zf_001(0.5)+zf_022(0.5)','lang_code':'z','speed':1.3,
                           'response_format':'mp3','stream':False,'volume_multiplier':None,
                           'return_download_link':False,'download_format':None,
                           'normalization_options':None,'auth_type':'basic','username':'',
                           'has_password':False,'has_authorization':False,'available':False}
    def access():
        return {'permissions':{key:True for key in ('summary','translation','title_shortening','daily_digest','tts')},
                'services':{'tts':True},'view_tts':enabled['tts'],'view_summary':enabled['summary'],
                'view_daily_digest':enabled.get('daily_digest',False),
                'view_translation':enabled.get('translation',False),'view_title_translation':enabled.get('title_translation',False),
                'view_title_shortening':enabled.get('shorten',False)}
    def route(r):
        path=urlsplit(r.request.url).path;calls.append((r.request.method,path))
        if path in ('/','/index.html'):
            r.fulfill(body=(ROOT/'frontend/index.html').read_text(),content_type='text/html');return
        asset=ROOT/'frontend'/path.lstrip('/')
        if path.endswith(('.png','.ico')) and asset.is_file():
            r.fulfill(body=asset.read_bytes(),content_type='image/png');return
        if path.startswith('/vendor/') and path.endswith('.js') and asset.is_file():
            r.fulfill(body=asset.read_bytes(),content_type='application/javascript');return
        data={}
        if path=='/auth/me':data={'user':user}
        elif path=='/settings':data={'access':access(),'theme_preference':theme,'notification_config':{}}
        elif path=='/api/news':data={'items':article_items,'total':2,'page':1,'size':30,'total_pages':1}
        elif path.startswith('/api/news/') and path.rsplit('/',1)[-1].isdigit():
            data={**article_items[int(path.rsplit('/',1)[-1])-1],**control.get('article_detail_override',{})}
        elif path.startswith('/ai/tts/listeners/'):
            assert r.request.method == 'DELETE' and r.request.headers.get('authorization') == 'Bearer mock'
            control.setdefault('released_listeners', []).append(path.rsplit('/', 1)[-1])
            r.fulfill(status=204);return
        elif path.startswith('/ai/tts/audio/'):
            assert r.request.headers.get('authorization')=='Bearer mock'
            r.fulfill(body=sample_audio(),content_type='audio/wav');return
        elif path.startswith('/ai/tts/jobs/'):
            if control.get('expired'):
                r.fulfill(status=410,json={'code':'TTS_EXPIRED','error':'文章或译文已更新，请重新生成'});return
            data={'id':'job-1','status':'failed' if control.get('job_failed') else 'ready' if control['ready'] else 'generating','has_summary':True}
            if control.get('job_failed'):data['error']='语音生成超时，请重试'
        elif path == '/ai/tts/daily-summary/2026-10-20':
            assert r.request.method == 'POST' and r.request.headers.get('authorization') == 'Bearer mock'
            data={'id':'digest-job','status':'ready','digest_date':'2026-10-20','required_preferences':['view_daily_digest']}
        elif path.startswith('/ai/tts/'):
            listener = r.request.headers.get('x-tts-listener', '')
            assert len(listener) == 32
            control.setdefault('listeners', {})[path] = listener
            if failure:
                r.fulfill(status=502,json={'code':'TTS_UPSTREAM_ERROR','error':'语音服务暂时不可用，请稍后重试'});return
            if path=='/ai/tts/2' and control['busy_for_2']:
                r.fulfill(status=429,json={'code':'TTS_BUSY','error':'已有语音正在生成，请稍后再试'});return
            control['expired']=False
            article=dict(article_items[int(path.rsplit('/',1)[-1])-1])
            if control.get('tts_title'):article['title']=control['tts_title']
            data={'id':'job-'+str(article['id']),'status':'ready' if control['ready'] else 'queued','article':article,'has_summary':True}
            data.update(control.get('reading_selection',{}))
            if control.get('segmented'):data['segmented']=True
            if control.get('stream'):data['stream_url']='/ai/tts/stream/'+data['id']
        elif path.startswith('/ai/result/'):
            data={**control['ai_result'],'access':access()}
        elif path=='/ai/results':data={'items':{str(item['id']):control['ai_result'] for item in article_items},'access':access()}
        elif path=='/ai/result-updates':data={'items':[],'cursor':'test|0','has_more':False,'access':access()}
        elif path=='/ai/daily-summary/today':
            data={'status':'completed','date':'2026-10-20','summary':'## 科技\n1. 城市交通正在发生变化。','article_count':1}
        elif path in ('/sources','/sources/public','/api/sources'):
            if not sources_available:
                r.fulfill(status=503,json={'error':'source metadata unavailable'});return
            data={'sources':sources or [],'aliases':aliases or {},'categories':['Tech'],'category_names':{'Tech':'科技动态'}}
        elif path=='/notifications':data={'items':[],'unread':0}
        elif path=='/admin/tts-config':
            if r.request.method=='PUT':
                control['saved_tts']=r.request.post_data_json
                control['tts_config'].update({key:value for key,value in control['saved_tts'].items()
                                              if key not in ('password','authorization','clear_password','clear_authorization')})
            data=control['tts_config']
        elif path=='/admin/tts-test':
            control['preview']=r.request.post_data_json
            r.fulfill(body=sample_audio(),content_type='audio/wav');return
        r.fulfill(json=data)
    context.route('**/*',route)
    page=context.new_page();errors=[]
    page.on('pageerror',lambda error:errors.append(str(error)))
    control['console_logs']=[]
    page.on('console',lambda message:control['console_logs'].append(message.text) if message.type in {'error','warning'} else None)
    page.goto('http://raynews.test/')
    page.wait_for_function('news.length===2' if guest else 'news.length===2 && userAutoSettings?.view_tts')
    return context,page,enabled,calls,errors,control


def test_daily_digest_plays_in_global_player_and_stops_on_revocation(browser, tmp_path):
    context,page,enabled,calls,errors,_=setup_page(
        browser, {'width':390,'height':844}, preferences={'daily_digest':True},
    )
    try:
        page.evaluate('showDailySummary()')
        expect(page.locator('#dailySummaryBody')).to_contain_text('城市交通正在发生变化')
        button = page.locator('#dailySummaryTts').bounding_box()
        assert button['width'] == button['height'] == page.locator('#dailySummaryOverlay .ai-close').bounding_box()['height']
        page.get_by_role('button', name='朗读每日总结').click()
        page.wait_for_function('!document.getElementById("ttsAudio").paused')
        assert page.locator('#ttsDisc').evaluate("el=>getComputedStyle(el).backgroundImage.includes('conic-gradient')")
        page.locator('#ttsDisc').click()
        expect(page.locator('#ttsTitle')).to_have_text('每日总结')
        assert page.locator('#ttsPlay').evaluate("el=>getComputedStyle(el).backgroundImage.includes('conic-gradient')")
        expect(page.locator('#ttsCover')).to_have_css('box-shadow','none')
        expect(page.locator('#ttsSource')).to_have_text('2026-10-20')
        expect(page.locator('#ttsPrevious')).to_be_disabled()
        expect(page.locator('#ttsNext')).to_be_disabled()
        page.screenshot(path=str(tmp_path / 'daily-digest-player.png'), animations='disabled')
        page.get_by_role('button', name='查看每日总结').click()
        expect(page.locator('#dailySummaryOverlay')).to_have_class('ai-overlay open')
        enabled['daily_digest'] = False
        page.evaluate('loadUserSettings()')
        expect(page.locator('#ttsDisc')).to_be_hidden()
        assert ('GET', '/ai/tts/audio/digest-job') in calls
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize('width,has_summary', [(390, True), (1280, False)])
def test_article_share_offers_link_and_downloadable_png(browser, width, has_summary, tmp_path):
    context,page,_,calls,errors,_ = setup_page(browser, {'width':width,'height':844}, theme='light',
                                             ai_result={'summary':'无人驾驶从试点逐渐走向日常应用。' if has_summary else ''})
    try:
        page.evaluate("""() => {
          Object.defineProperty(navigator, 'clipboard', {value:{writeText: async value => { window.copiedArticle = value; }}});
          navigator.canShare = payload => !!payload.files?.length;
          navigator.share = async ({files,url}) => { window.sharedCardType = files?.[0]?.type; window.sharedArticle = url; };
          const fillText = CanvasRenderingContext2D.prototype.fillText;
          window.shareText = [];
          CanvasRenderingContext2D.prototype.fillText = function (text, ...args) {
            shareText.push(text);
            return fillText.call(this, text, ...args);
          };
        }""")
        page.locator('#list .item[data-id="1"]').click()
        expect(page.locator('#articleBody')).to_contain_text('城市交通正在发生变化')
        page.get_by_role('button', name='分享', exact=True).click()
        dialog = page.locator('#articleShareDialog')
        expect(dialog).to_have_accessible_name('分享文章')
        expect(dialog).to_be_visible()
        expected_url = 'http://raynews.test/#/article/26-10-20-1'
        expect(dialog.get_by_label('文章链接')).to_be_hidden()
        expect(dialog.get_by_role('button', name='分享图片', exact=True)).to_be_visible()
        dialog.get_by_role('button', name='分享链接', exact=True).click()
        expect(dialog.get_by_label('文章链接')).to_have_value(expected_url)
        assert page.evaluate('window.sharedArticle') == expected_url
        dialog.get_by_role('button', name='复制链接').click()
        assert page.evaluate('window.copiedArticle') == expected_url
        dialog.get_by_role('button', name='返回分享选项').click()
        dialog.get_by_role('button', name='分享图片', exact=True).click()
        expect(dialog).to_have_accessible_name('分享图片')
        expect(dialog.get_by_alt_text('文章分享卡片预览')).to_be_visible()
        dialog.get_by_role('button', name='发送图片').click()
        assert page.evaluate('window.sharedCardType') == 'image/png'
        assert page.evaluate("document.getElementById('shareCardPreview').naturalWidth === 1680")
        rendered = page.evaluate('shareText')
        assert ARTICLES[0]['title'] in ''.join(rendered)
        assert '科技观察' in rendered
        assert ('AI 摘要' in rendered) == has_summary
        assert not any(method == 'POST' and path.startswith('/ai/') for method, path in calls)
        pixels = dialog.get_by_alt_text('文章分享卡片预览').evaluate("""(image, hasSummary) => {
          const canvas = document.createElement('canvas');
          canvas.width = image.naturalWidth;
          canvas.height = image.naturalHeight;
          const context = canvas.getContext('2d', {willReadFrequently:true});
          context.drawImage(image, 0, 0);
          const rgb = (x, y) => [...context.getImageData(x, y, 1, 1).data].slice(0, 3);
          const qrTop = canvas.height - 332;
          const summaryTop = canvas.height - 626;
          const imageData = context.getImageData(0, 0, canvas.width, canvas.height).data;
          const opaque = imageData.every((channel, index) => index % 4 !== 3 || channel === 255);
          return {
            opaque,
            previewRadius: parseFloat(getComputedStyle(image).borderTopLeftRadius),
            quietZone: rgb(1324 + 16, qrTop + 17),
            firstModule: rgb(1324 + 17, qrTop + 17),
            summary: hasSummary ? [
              rgb(122, summaryTop + 45),
              rgb(1558, summaryTop + 50),
              rgb(113, summaryTop + 45),
              rgb(80, summaryTop + 45)
            ] : null
          };
        }""", has_summary)
        assert pixels['quietZone'] == [255, 255, 255]
        assert pixels['firstModule'] == [17, 27, 49]
        assert pixels['opaque']
        assert pixels['previewRadius'] > 0
        if has_summary:
            blue_edge, warm_edge, halo, outside = pixels['summary']
            assert blue_edge[2] > 200 and blue_edge[0] < 120
            assert warm_edge[0] > 190 and warm_edge[0] > warm_edge[2]
            assert outside[2] + 15 < halo[2] < blue_edge[2]
            assert max(outside) < 110
        with page.expect_download() as event:
            dialog.get_by_role('button', name='下载 PNG').click()
        assert event.value.suggested_filename == 'raynews-1.png'
        assert event.value.path().read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
        event.value.save_as(tmp_path / f'raynews-card-{width}.png')
        page.screenshot(path=str(tmp_path / f'png-share-{width}.png'))
        page.keyboard.press('Escape')
        expect(dialog).to_be_hidden()
        expect(page.locator('#overlay')).to_have_class('overlay open')
        expect(page.locator('.tts-speaker')).to_be_in_viewport()
        assert not errors
    finally:
        context.close()


@pytest.mark.parametrize('viewport,theme', [({'width':390,'height':844},'dark'),({'width':390,'height':844},'light'),({'width':1280,'height':900},'dark')])
def test_playback_controls_navigation_queue_and_logout(browser,viewport,theme,tmp_path):
    context,page,enabled,calls,errors,_=setup_page(browser,viewport,theme)
    try:
        assert page.title()=='RayNews'
        page.locator('#list .item[data-id="1"]').click()
        expect(page.locator('#articleBody')).to_contain_text('城市交通')
        actions=page.locator('#aiActions button')
        expect(actions.nth(0)).to_have_attribute('aria-label','语音阅读')
        expect(actions.nth(1)).to_have_text('摘要')
        actions.nth(0).click()
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
        expect(page.locator('#ttsDisc')).to_be_visible()
        page.locator('#ttsDisc').click()
        expect(page.get_by_role('dialog',name=ARTICLES[0]['title'])).to_be_visible()
        expect(page.locator('#ttsDuration')).to_have_text('01:00')
        expect(page.locator('#ttsPrevious')).to_be_disabled()
        expect(page.locator('#ttsNext')).to_be_enabled()
        if page.evaluate('document.getElementById("ttsAudio").paused'):page.locator('#ttsPlay').click()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
        page.locator('#ttsPlay').click()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放')
        page.locator('#ttsSeek').fill('500')
        assert 29 <= page.evaluate('document.getElementById("ttsAudio").currentTime') <= 31
        page.locator('#ttsSpeed').select_option('1.2')
        assert page.evaluate('document.getElementById("ttsAudio").playbackRate')==1.2
        page.locator('#ttsPlay').click()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        panel=page.locator('.tts-panel').bounding_box()
        assert panel['x']>=0 and panel['y']>=0 and panel['y']+panel['height']<=viewport['height']+1
        screenshot_dir=Path(os.environ.get('RAYNEWS_QA_SCREENSHOT_DIR',str(tmp_path)))
        screenshot_dir.mkdir(parents=True,exist_ok=True)
        page.screenshot(path=str(screenshot_dir/f'tts-player-{viewport["width"]}-{theme}.png'))
        page.locator('#ttsCollapse').click()
        expect(page.locator('#ttsDisc')).to_have_class('tts-disc playing')
        expect(page.locator('#overlay')).to_have_css('transform','none')
        page.screenshot(path=str(screenshot_dir/f'tts-disc-{viewport["width"]}-{theme}.png'))
        page.locator('#backBtn').click()
        expect(page.locator('#overlay')).not_to_have_class('overlay open')
        assert not page.evaluate('document.getElementById("ttsAudio").paused')
        page.locator('#list .item[data-id="2"]').click()
        assert page.locator('#ttsDisc').get_attribute('title').endswith(ARTICLES[0]['title'])
        page.locator('#ttsDisc').click()
        page.locator('#ttsNext').click()
        expect(page.locator('#ttsTitle')).to_have_text(ARTICLES[1]['title'])
        expect(page.locator('#ttsNext')).to_be_disabled()
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
        page.evaluate('logout()')
        expect(page.locator('#ttsDisc')).to_be_hidden()
        expect(page.locator('#ttsOverlay')).to_be_hidden()
        assert not page.locator('#ttsAudio').get_attribute('src')
        assert len([p for method,p in calls if method=='POST' and p.startswith('/ai/tts/')])==2
        assert errors==[]
    finally:context.close()


def test_error_retry_and_revoked_summary(browser):
    context,page,enabled,calls,errors,_=setup_page(browser,{'width':390,'height':844},failure=True)
    try:
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        expect(page.locator('#ttsDisc')).to_be_visible()
        page.locator('#ttsDisc').click()
        expect(page.locator('#ttsStatus')).to_contain_text('语音服务暂时不可用')
        expect(page.locator('#ttsRetry')).to_be_visible()
        expect(page.locator('#ttsPlay')).to_be_disabled()
        expect(page.locator('#ttsDisc')).not_to_have_class('tts-disc busy')
        page.locator('#ttsRetry').click()
        expect(page.locator('#ttsStatus')).to_contain_text('语音服务暂时不可用')
        enabled['tts']=False
        page.evaluate('loadUserSettings()')
        expect(page.locator('#ttsOverlay')).to_be_hidden()
        expect(page.locator('#ttsDisc')).to_be_hidden()
        assert errors==[]
    finally:context.close()


def test_admin_config_defaults_and_secret_fields(browser):
    context,page,_,calls,errors,control=setup_page(browser,{'width':390,'height':844},role='admin')
    try:
        page.evaluate('openAdminSettings();switchAdminTab("ai");switchAdminAiTab("tts")')
        expect(page.locator('#ttsEndpoint')).to_have_value('')
        expect(page.locator('#ttsUsername')).to_have_value('')
        expect(page.locator('#ttsLang')).to_have_value('z')
        expect(page.locator('#ttsVoice')).to_have_value('zf_001(0.5)+zf_022(0.5)')
        expect(page.locator('#ttsResponseFormat')).to_have_value('MP3')
        expect(page.locator('#ttsResponseFormat')).to_have_attribute('readonly','')
        expect(page.locator('#ttsPassword')).to_have_value('')
        expect(page.locator('#ttsPassword')).to_have_attribute('placeholder','尚未配置')
        expect(page.locator('#ttsCustomAuth')).to_be_hidden()
        page.locator('#ttsAuthType').select_option('authorization')
        expect(page.locator('#ttsCustomAuth')).to_be_visible()
        expect(page.locator('#ttsPassword')).to_be_hidden()
        page.locator('#ttsAuthType').select_option('basic')
        page.locator('#ttsSynthesisSpeed').fill('3.5')
        page.locator('#ttsVolumeMultiplier').fill('0.8')
        page.locator('#ttsLang').fill('')
        page.locator('#ttsStream').check()
        page.locator('#ttsReturnDownloadLink').check()
        expect(page.locator('#ttsDownloadFormat')).to_have_value('MP3')
        expect(page.locator('#ttsDownloadFormat')).to_have_attribute('readonly','')
        page.locator('#adminTabTts .tts-normalization summary').click()
        page.locator('#ttsNormalizationDefault').uncheck()
        page.locator('#ttsUnitNormalization').check()
        page.locator('#ttsUrlNormalization').uncheck()
        page.locator('#ttsModel').fill('custom-voice')
        expect(page.locator('#ttsCompatibility')).to_be_visible()
        page.locator('#ttsTestConfig').click()
        expect(page.locator('#ttsConfigStatus')).to_contain_text('测试成功')
        assert control['preview']['model']=='custom-voice' and control['preview']['speed']==3.5
        assert not control.get('saved_tts')
        page.locator('#ttsModel').fill('kokoro')
        expect(page.locator('#ttsCompatibility')).to_be_hidden()
        page.locator('#ttsSaveConfig').click()
        expect(page.locator('#ttsConfigStatus')).to_have_text('语音配置已保存。')
        assert control['saved_tts']['voice']=='zf_001(0.5)+zf_022(0.5)'
        assert control['saved_tts']['response_format']=='mp3'
        assert control['saved_tts']['speed']==3.5
        assert control['saved_tts']['lang_code'] is None
        assert control['saved_tts']['stream'] is True
        assert control['saved_tts']['volume_multiplier']==0.8
        assert control['saved_tts']['download_format']=='mp3'
        assert control['saved_tts']['normalization_options']['unit_normalization'] is True
        assert control['saved_tts']['normalization_options']['url_normalization'] is False
        expect(page.locator('#ttsResponseFormat')).to_have_value('MP3')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert errors==[]
        assert control['console_logs']==[]
    finally:context.close()


def test_queued_generation_then_summary_revocation(browser):
    context,page,enabled,calls,errors,control=setup_page(browser,{'width':390,'height':844})
    try:
        control['ready']=False
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        expect(page.locator('#ttsDisc')).to_have_class('tts-disc busy')
        page.locator('#ttsDisc').click()
        expect(page.locator('#ttsStatus')).to_contain_text('正在整理文章并生成语音')
        expect(page.locator('#ttsPlay')).to_be_disabled()
        control['ready']=True
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
        expect(page.locator('#ttsPlay')).to_be_enabled()
        enabled['summary']=False
        page.evaluate('loadUserSettings()')
        expect(page.locator('#ttsOverlay')).to_be_hidden()
        expect(page.locator('#ttsDisc')).to_be_hidden()
        assert not page.locator('#ttsAudio').get_attribute('src')
        assert errors==[]
    finally:context.close()


@pytest.mark.parametrize('stop_first',[False,True])
def test_switch_during_generation_waits_for_server_slot(browser,stop_first):
    context,page,_,calls,errors,control=setup_page(browser,{'width':390,'height':844})
    try:
        control['ready']=False
        control['busy_for_2']=True
        page.evaluate('void RayNewsTTS.start(1)')
        expect(page.locator('#ttsDisc')).to_have_class('tts-disc busy')
        page.wait_for_function("performance.getEntriesByType('resource').some(entry => entry.name.endsWith('/ai/tts/1'))")
        page.locator('#ttsDisc').click()
        if stop_first:
            page.locator('#ttsStop').click()
            expect(page.locator('#ttsDisc')).to_be_hidden()
            page.evaluate('void RayNewsTTS.start(2)')
            page.locator('#ttsDisc').click()
        else:
            page.locator('#ttsNext').click()
        expect(page.locator('#ttsStatus')).to_contain_text('空出后会自动开始当前文章')
        assert control['listeners']['/ai/tts/1'] in control['released_listeners']
        stop_path = '/ai/tts/listeners/' + control['listeners']['/ai/tts/1']
        assert calls.index(('DELETE', stop_path)) < calls.index(('POST', '/ai/tts/2'))
        assert control['listeners']['/ai/tts/1'] != control['listeners']['/ai/tts/2']
        expect(page.locator('#ttsRetry')).to_be_hidden()
        control['busy_for_2']=False
        control['ready']=True
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")',timeout=10000)
        expect(page.locator('#ttsTitle')).to_have_text(ARTICLES[1]['title'])
        assert sum(method=='POST' and path=='/ai/tts/2' for method,path in calls)>=2
        assert errors==[]
    finally:context.close()


def test_replacing_login_releases_the_old_tts_listener(browser):
    context, page, _, calls, errors, control = setup_page(browser, {'width':390,'height':844})
    try:
        control['ready'] = False
        with page.expect_response(lambda response: response.url.endswith('/ai/tts/1')):
            page.evaluate('void RayNewsTTS.start(1)')
        expect(page.locator('#ttsDisc')).to_have_class('tts-disc busy')
        listener = control['listeners']['/ai/tts/1']
        path = '/ai/tts/listeners/' + listener
        with page.expect_response(lambda response: response.url.endswith(path)):
            page.evaluate("saveAuth('replacement', {...authUser, id:8})")
        expect(page.locator('#ttsDisc')).to_be_hidden()
        assert ('DELETE', path) in calls and control['released_listeners'] == [listener]
        assert not errors
    finally:
        context.close()


def enable_stream(page, control):
    control.update(ready=False, stream=True)
    page.evaluate("""() => {
      const original=window.fetch;
      window.streamProbe={requests:0,cancelled:0,authorization:''};
      window.fetch=(url,options)=>{
        if (!String(url).startsWith('/ai/tts/stream/')) return original(url,options);
        streamProbe.requests++;streamProbe.authorization=options.headers.Authorization;
        return Promise.resolve(new Response(new ReadableStream({
          start(controller){
            streamProbe.push=seconds=>{
              // Valid silent MPEG-1 Layer III frames: 128 kbit/s, 44.1 kHz mono.
              const frames=Math.ceil(seconds*44100/1152),bytes=new Uint8Array(frames*417);
              for(let i=0;i<frames;i++)bytes.set([0xff,0xfb,0x90,0xc0],i*417);
              controller.enqueue(bytes);
            };
            streamProbe.close=()=>controller.close();
            options.signal.addEventListener('abort',()=>{
              streamProbe.cancelled++;
              try{controller.error(new DOMException('Aborted','AbortError'));}catch(_){}
            },{once:true});
          },
          cancel(){streamProbe.cancelled++;}
        }),{headers:{'Content-Type':'audio/mpeg'}}));
      };
    }""")


@pytest.mark.parametrize('width',[390,1280])
def test_stream_starts_after_five_seconds_before_eof(browser,width,tmp_path):
    context,page,_,calls,errors,control=setup_page(browser,{'width':width,'height':900})
    try:
        enable_stream(page,control)
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.locator('#ttsDisc').click()
        page.wait_for_function('streamProbe.requests===1')
        expect(page.locator('#ttsStatus')).to_contain_text('约 5 秒音频就绪')
        assert page.evaluate('streamProbe.authorization')=='Bearer mock'
        page.evaluate('streamProbe.push(2)')
        page.wait_for_function('document.getElementById("ttsAudio").buffered.length>0')
        assert page.evaluate('document.getElementById("ttsAudio").paused')
        expect(page.locator('#ttsPlay')).to_be_disabled()
        page.evaluate('streamProbe.push(4)')
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
        expect(page.locator('#ttsStatus')).to_contain_text('边生成边播放')
        expect(page.locator('#ttsSeek')).to_be_disabled()
        expect(page.locator('#ttsDuration')).to_have_text('--:--')
        assert control['ready'] is False
        assert not any('/ai/tts/audio/' in path for _,path in calls)
        screenshot_dir=Path(os.environ.get('RAYNEWS_QA_SCREENSHOT_DIR',str(tmp_path)))
        screenshot_dir.mkdir(parents=True,exist_ok=True)
        page.screenshot(path=str(screenshot_dir/f'tts-stream-{width}.png'),animations='disabled')
        page.locator('#ttsPlay').click()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放')
        page.evaluate('streamProbe.push(2)')
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放')
        control['ready']=True
        page.evaluate('streamProbe.close()')
        expect(page.locator('#ttsStatus')).not_to_contain_text('边生成边播放')
        expect(page.locator('#ttsSeek')).to_be_enabled()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放')
        page.locator('#ttsSeek').fill('500')
        assert 3.5 <= page.evaluate('document.getElementById("ttsAudio").currentTime') <= 4.5
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        assert errors==[]
        assert control['console_logs']==[]
    finally:context.close()


def test_segmented_stream_starts_at_three_seconds_and_plays_through_next_segment(browser):
    context, page, _, _, errors, control = setup_page(browser, {'width':390,'height':844})
    try:
        enable_stream(page, control)
        control['segmented'] = True
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.locator('#ttsDisc').click()
        page.wait_for_function('streamProbe.requests===1')
        expect(page.locator('#ttsStatus')).to_contain_text('约 3 秒音频就绪')
        page.evaluate('streamProbe.push(2)')
        page.wait_for_function('document.getElementById("ttsAudio").buffered.length>0')
        expect(page.locator('#ttsPlay')).to_be_disabled()
        page.evaluate('streamProbe.push(2)')
        page.wait_for_function('document.getElementById("ttsAudio").currentTime > 0.5')
        page.evaluate('streamProbe.push(4)')
        page.wait_for_function('document.getElementById("ttsAudio").currentTime > 4.25')
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label', '暂停')
        assert page.evaluate('streamProbe.requests') == 1
        assert not errors
        control['ready'] = True
        page.evaluate('streamProbe.close()')
        expect(page.locator('#ttsSeek')).to_be_enabled()
    finally:
        context.close()


@pytest.mark.parametrize('outcome',['short','failed','stop','switch','logout'])
def test_stream_completion_failure_and_cancellation(browser,outcome):
    context,page,_,calls,errors,control=setup_page(browser,{'width':390,'height':844})
    try:
        enable_stream(page,control)
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.locator('#ttsDisc').click()
        page.wait_for_function('streamProbe.requests===1')
        page.evaluate('streamProbe.push(1)')
        page.wait_for_function('document.getElementById("ttsAudio").buffered.length>0')
        if outcome=='short':
            control['ready']=True
            page.evaluate('streamProbe.close()')
            expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
            expect(page.locator('#ttsSeek')).to_be_enabled()
        elif outcome=='failed':
            control['job_failed']=True
            page.evaluate('streamProbe.close()')
            expect(page.locator('#ttsStatus')).to_contain_text('语音生成超时')
            expect(page.locator('#ttsRetry')).to_be_visible()
            expect(page.locator('#ttsPlay')).to_be_disabled()
            assert not page.locator('#ttsAudio').get_attribute('src')
        else:
            if outcome=='stop':page.locator('#ttsStop').click()
            elif outcome=='logout':page.evaluate('logout()')
            else:
                control['ready']=True
                page.locator('#ttsNext').click()
                expect(page.locator('#ttsTitle')).to_have_text(ARTICLES[1]['title'])
                expect(page.locator('#ttsPlay')).to_be_enabled()
            page.wait_for_function('streamProbe.cancelled>0')
            if outcome!='switch':
                expect(page.locator('#ttsDisc')).to_be_hidden()
                assert not page.locator('#ttsAudio').get_attribute('src')
        assert errors==[]
    finally:context.close()


def test_stream_unsupported_browser_uses_complete_audio(browser):
    context,page,_,calls,errors,control=setup_page(browser,{'width':390,'height':844})
    try:
        control.update(ready=False,stream=True)
        page.evaluate('window.MediaSource=undefined')
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.locator('#ttsDisc').click()
        expect(page.locator('#ttsPlay')).to_be_disabled()
        control['ready']=True
        expect(page.locator('#ttsPlay')).to_be_enabled()
        assert any('/ai/tts/audio/' in path for _,path in calls)
        assert not any('/ai/tts/stream/' in path for _,path in calls)
        assert errors==[]
    finally:context.close()


def test_stream_recovers_audio_quota_and_restores_seek_history(browser):
    context,page,_,calls,errors,control=setup_page(browser,{'width':390,'height':844})
    try:
        enable_stream(page,control)
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.locator('#ttsDisc').click()
        page.wait_for_function('streamProbe.requests===1')
        page.evaluate('streamProbe.push(8)')
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
        page.locator('#ttsPlay').click()
        page.evaluate("""() => {
          document.getElementById('ttsAudio').currentTime=5;
          const append=SourceBuffer.prototype.appendBuffer;
          let first=true;
          SourceBuffer.prototype.appendBuffer=function(bytes){
            if(first){first=false;throw new DOMException('Audio buffer full','QuotaExceededError');}
            return append.call(this,bytes);
          };
          streamProbe.push(2);
        }""")
        page.wait_for_function('document.getElementById("ttsAudio").buffered.start(0)>0')
        control['ready']=True
        page.evaluate('streamProbe.close()')
        expect(page.locator('#ttsSeek')).to_be_enabled()
        expect(page.locator('#ttsDuration')).to_have_text('01:00')
        assert 4.5 <= page.evaluate('document.getElementById("ttsAudio").currentTime') <= 5.5
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放')
        page.locator('#ttsSeek').fill('0')
        assert page.evaluate('document.getElementById("ttsAudio").currentTime')==0
        assert any('/ai/tts/audio/' in path for _,path in calls)
        assert errors==[]
    finally:context.close()


TRANSLATED_ARTICLES=[{**ARTICLES[0],
    'title':'A very long original English headline describing modern city transportation technology',
    'body_html':'<p>The original English article describes transportation technology.</p>'},ARTICLES[1]]
TRANSLATED_RESULT={
    'summary':'城市交通技术带来了新的变化。',
    'title_summary':'Short original headline',
    'title_translation':'关于现代城市交通技术发展与影响的一篇完整中文译名',
    'translated_title_summary':'城市交通技术新进展',
    'translation':json.dumps({'html':'<p>这是已经翻译完成的中文正文，包含 1.3% 的增长数据。</p>'}),
}


def translated_page(browser,viewport,theme='dark'):
    result=setup_page(browser,viewport,theme,articles=TRANSLATED_ARTICLES,ai_result=TRANSLATED_RESULT,
                      preferences={'translation':True,'title_translation':True,'shorten':True})
    control=result[-1]
    control['tts_title']=TRANSLATED_RESULT['translated_title_summary']
    control['reading_selection']={'has_translation':True,'title_kind':'translated_title_summary',
        'required_preferences':['view_translation','view_title_translation','view_title_shortening']}
    return result


@pytest.mark.parametrize('width,theme',[(390,'dark'),(390,'light'),(1280,'dark')])
def test_tts_title_matches_translated_page_and_action_buttons_are_uniform(browser,width,theme,tmp_path):
    context,page,_,calls,errors,control=translated_page(browser,{'width':width,'height':844},theme)
    try:
        assert page.title()=='RayNews'
        page.locator('#list .item[data-id="1"]').click()
        heading=page.locator('#articleWrap > h1')
        expect(heading).to_have_text(TRANSLATED_RESULT['translated_title_summary'])
        expect(page.locator('#articleBody')).to_contain_text('已经翻译完成的中文正文')
        assert page.locator('#articleBody').evaluate("""el=>{
            const badge=getComputedStyle(el,'::before')
            return badge.display==='block' && parseFloat(badge.marginBottom)>0 &&
                   parseFloat(badge.fontSize)>=parseFloat(getComputedStyle(el).fontSize)*.8
        }""")
        expect(page.locator('#articleBody')).not_to_contain_text('original English article')
        buttons=page.locator('#aiActions button')
        sizes=[button.bounding_box() for button in buttons.all()]
        assert len(sizes)==3
        assert max(size['height'] for size in sizes)-min(size['height'] for size in sizes)<=1
        assert max(size['width'] for size in sizes)-min(size['width'] for size in sizes)<=1
        assert all(size['height'] >= 32 for size in sizes)
        styles=buttons.evaluate_all("nodes=>nodes.map(node=>{const s=getComputedStyle(node);return [s.color,s.borderRadius,s.padding].join('|')})")
        assert len(set(styles))==1
        # Summary and translation are visible. Playback has not started.
        buttons.evaluate_all("nodes => Promise.all(nodes.flatMap(node => node.getAnimations().map(a => a.finished)))")
        backgrounds=buttons.evaluate_all("nodes=>nodes.map(node=>getComputedStyle(node).backgroundColor)")
        assert backgrounds[1] == backgrounds[2] != backgrounds[0]
        assert page.locator('.tts-speaker svg').bounding_box()['height']==14
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        screenshot_dir=Path(os.environ.get('RAYNEWS_QA_SCREENSHOT_DIR',str(tmp_path)))
        screenshot_dir.mkdir(parents=True,exist_ok=True)
        page.screenshot(path=str(screenshot_dir/f'tts-actions-{width}-{theme}.png'),animations='disabled')
        buttons.nth(0).click()
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
        page.locator('#ttsDisc').click()
        expect(page.locator('#ttsTitle')).to_have_text(heading.inner_text())
        expect(page.locator('#ttsSource')).to_contain_text('译文朗读')
        expect(page.locator('#ttsPlay')).to_be_enabled()
        assert errors==[] and control['console_logs']==[]
    finally:context.close()


@pytest.mark.parametrize('preference',['translation','title_translation','shorten'])
def test_selected_translation_and_title_preferences_stop_old_audio(browser,preference):
    context,page,enabled,_,errors,_=translated_page(browser,{'width':390,'height':844})
    try:
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
        enabled[preference]=False
        page.evaluate('loadUserSettings()')
        expect(page.locator('#ttsDisc')).to_be_hidden()
        expect(page.locator('#ttsOverlay')).to_be_hidden()
        assert not page.locator('#ttsAudio').get_attribute('src')
        assert errors==[]
    finally:context.close()


def test_clicking_current_article_replaces_expired_audio_after_content_changes(browser):
    context,page,_,calls,errors,control=translated_page(browser,{'width':390,'height':844})
    try:
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
        old_url=page.locator('#ttsAudio').get_attribute('src')
        control['ai_result']={**control['ai_result'],'translated_title_summary':'更新后的交通标题'}
        control['tts_title']='更新后的交通标题'
        page.evaluate('autoDisplaySummary(1)')
        expect(page.locator('#articleWrap > h1')).to_have_text('更新后的交通标题')
        control['expired']=True
        page.locator('.tts-speaker').click()
        page.wait_for_function('old=>document.getElementById("ttsAudio").src.startsWith("blob:") && document.getElementById("ttsAudio").src!==old',arg=old_url)
        expect(page.locator('#ttsTitle')).to_have_text('更新后的交通标题')
        assert sum(method=='POST' and path=='/ai/tts/1' for method,path in calls)==2
        assert errors==[]
    finally:context.close()


@pytest.mark.parametrize('paused',[False,True])
def test_translation_arriving_during_playback_replaces_original_and_preserves_pause(browser,paused):
    initial={key:value for key,value in TRANSLATED_RESULT.items() if key!='translation'}
    context,page,_,calls,errors,control=setup_page(browser,{'width':390,'height':844},
        articles=TRANSLATED_ARTICLES,ai_result=initial,
        preferences={'translation':True,'title_translation':True,'shorten':True})
    try:
        control['tts_title']=initial['translated_title_summary']
        control['reading_selection']={'has_translation':False,'title_kind':'translated_title_summary',
            'required_preferences':['view_title_translation','view_title_shortening']}
        page.locator('#list .item[data-id="1"]').click()
        expect(page.locator('#articleBody')).to_contain_text('original English article')
        page.locator('.tts-speaker').click()
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
        page.locator('#ttsDisc').click()
        if page.evaluate('document.getElementById("ttsAudio").paused'):page.locator('#ttsPlay').click()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
        if paused:page.locator('#ttsPlay').click()
        old_url=page.locator('#ttsAudio').get_attribute('src')
        control['ai_result']={**TRANSLATED_RESULT}
        control['reading_selection']={'has_translation':True,'title_kind':'translated_title_summary',
            'required_preferences':['view_translation','view_title_translation','view_title_shortening']}
        control['expired']=True
        page.evaluate('autoDisplaySummary(1)')
        expect(page.locator('#articleBody')).to_contain_text('已经翻译完成的中文正文')
        page.wait_for_function('old=>document.getElementById("ttsAudio").src.startsWith("blob:") && document.getElementById("ttsAudio").src!==old',arg=old_url)
        expect(page.locator('#ttsSource')).to_contain_text('译文朗读')
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放' if paused else '暂停')
        assert sum(method=='POST' and path=='/ai/tts/1' for method,path in calls)==2
        assert errors==[]
    finally:context.close()


@pytest.mark.parametrize('paused',[False,True])
def test_translation_refresh_preserves_pause_with_streaming_audio(browser,paused):
    initial={key:value for key,value in TRANSLATED_RESULT.items() if key!='translation'}
    context,page,_,calls,errors,control=setup_page(browser,{'width':390,'height':844},
        articles=TRANSLATED_ARTICLES,ai_result=initial,
        preferences={'translation':True,'title_translation':True,'shorten':True})
    try:
        control['tts_title']=initial['translated_title_summary']
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
        page.locator('#ttsDisc').click()
        if page.evaluate('document.getElementById("ttsAudio").paused'):page.locator('#ttsPlay').click()
        if paused:page.locator('#ttsPlay').click()
        enable_stream(page,control)
        control['ai_result']={**TRANSLATED_RESULT}
        control['reading_selection']={'has_translation':True,'title_kind':'translated_title_summary',
            'required_preferences':['view_translation','view_title_translation','view_title_shortening']}
        control['expired']=True
        page.evaluate('autoDisplaySummary(1)')
        page.wait_for_function('streamProbe.requests===1')
        page.evaluate('streamProbe.push(6)')
        expect(page.locator('#ttsPlay')).to_be_enabled()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放' if paused else '暂停')
        expect(page.locator('#ttsSource')).to_contain_text('译文朗读')
        control['ready']=True
        page.evaluate('streamProbe.close()')
        expect(page.locator('#ttsSeek')).to_be_enabled()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放' if paused else '暂停')
        assert sum(method=='POST' and path=='/ai/tts/1' for method,path in calls)==2
        assert errors==[]
    finally:context.close()


@pytest.mark.parametrize('width,ordinary_mse', [(390,False),(1024,True)])
def test_managed_media_source_streams_with_remote_playback_disabled(browser,width,ordinary_mse):
    """Model WebKit's MMS-only iPhone and MMS+MSE iPad API surfaces."""
    context,page,_,calls,errors,control=setup_page(browser,{'width':width,'height':900})
    try:
        enable_stream(page,control)
        page.evaluate("""ordinary => {
          const Native=window.MediaSource;
          window.managedProbe={instances:0};
          window.ManagedMediaSource=class extends Native {
            constructor(){super();managedProbe.instances++;}
            addSourceBuffer(type){
              if(!document.getElementById('ttsAudio').disableRemotePlayback)
                throw new Error('ManagedMediaSource requires remote playback disabled');
              return super.addSourceBuffer(type);
            }
          };
          if(!ordinary)window.MediaSource=undefined;
        }""",ordinary_mse)
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.locator('#ttsDisc').click()
        page.wait_for_function('streamProbe.requests===1')
        assert page.evaluate('managedProbe.instances')==1
        assert page.evaluate('document.getElementById("ttsAudio").disableRemotePlayback')
        page.evaluate('streamProbe.push(6)')
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
        expect(page.locator('#ttsSeek')).to_be_disabled()
        assert not control['ready']
        control['ready']=True
        page.evaluate('streamProbe.close()')
        expect(page.locator('#ttsSeek')).to_be_enabled()
        assert not any('/ai/tts/audio/' in path for _,path in calls)
        assert errors==[]
    finally:context.close()


@pytest.mark.parametrize('guest,metadata',[(True,False),(True,True),(False,False),(False,True)])
def test_curated_source_is_the_only_article_and_player_label(browser,guest,metadata,tmp_path):
    articles=[{**item,'source':'旧AI来源','group_source':'旧AI来源','feed_source':'旧订阅源',
               'origin_source':'旧出处','display_source':'管理员确认来源',
               'display_source_key':'旧AI来源','source_curated':True} for item in ARTICLES]
    sources=[{'source':'旧AI来源','label':'管理员确认来源','category':'Tech','status':'manual'}] if metadata else []
    context,page,_,_,errors,_=setup_page(browser,{'width':390,'height':844},
        articles=articles,guest=guest,sources=sources,sources_available=metadata)
    try:
        badge=page.locator('#list .item[data-id="1"] .badge')
        expect(badge).to_have_text('管理员确认来源')
        expect(badge).to_have_attribute('title','管理员确认来源')
        page.locator('#list .item[data-id="1"]').click()
        expect(page.locator('#articleWrap .article-meta .badge')).to_have_text('管理员确认来源')
        for old in ('旧AI来源','旧订阅源','旧出处'):
            expect(page.locator('#articleWrap .article-meta')).not_to_contain_text(old)
        if not guest:
            page.locator('.tts-speaker').click()
            page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
            page.locator('#ttsDisc').click()
            expect(page.locator('#ttsSource')).to_contain_text('管理员确认来源')
            expect(page.locator('#ttsSource')).not_to_contain_text('旧AI来源')
            assert page.evaluate('navigator.mediaSession.metadata.artist')=='管理员确认来源'
        screenshot_dir=Path(os.environ.get('RAYNEWS_QA_SCREENSHOT_DIR',str(tmp_path)))
        screenshot_dir.mkdir(parents=True,exist_ok=True)
        page.screenshot(path=str(screenshot_dir/f'curated-source-guest-{guest}-metadata-{metadata}.png'),animations='disabled')
        assert errors==[]
    finally:context.close()


@pytest.mark.parametrize('managed_support',['unsupported','throws'])
def test_unsupported_managed_source_keeps_working_ordinary_streaming(browser,managed_support):
    context,page,_,_,errors,control=setup_page(browser,{'width':390,'height':844})
    try:
        enable_stream(page,control)
        page.evaluate("""support=>{
          window.ManagedMediaSource=class {
            static isTypeSupported(){if(support==='throws')throw new Error('Unsupported');return false;}
            constructor(){throw new Error('Unsupported managed source must not be instantiated');}
          };
        }""",managed_support)
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.wait_for_function('streamProbe.requests===1')
        page.evaluate('streamProbe.push(6)')
        page.locator('#ttsDisc').click()
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
        assert not page.evaluate('document.getElementById("ttsAudio").disableRemotePlayback')
        control['ready']=True
        page.evaluate('streamProbe.close()')
        expect(page.locator('#ttsSeek')).to_be_enabled()
        assert errors==[]
    finally:context.close()


@pytest.mark.parametrize('guest',[False,True])
def test_fresh_detail_replaces_source_names_from_cached_lists(browser,guest):
    context,page,_,_,errors,control=setup_page(browser,{'width':390,'height':844},guest=guest,sources_available=False)
    try:
        control['article_detail_override']={'display_source':'刚刚更新的管理员来源',
                                          'display_source_key':'curated','source_curated':True}
        page.locator('#list .item[data-id="1"]').click()
        expect(page.locator('#articleWrap .article-meta .badge')).to_have_text('刚刚更新的管理员来源')
        expect(page.locator('#list .item[data-id="1"] .badge')).to_have_text('刚刚更新的管理员来源')
        assert errors==[]
    finally:context.close()


@pytest.mark.parametrize('guest',[False,True])
def test_cached_article_source_follows_shared_aliases_without_old_names_in_tooltips(browser,guest):
    sources=[{'source':'最终来源','label':'管理员合并来源','category':'Tech','status':'manual'}]
    aliases={'科技观察':'中间来源','中间来源':'最终来源'}
    context,page,_,_,errors,_=setup_page(browser,{'width':390,'height':844},
        guest=guest,sources=sources,aliases=aliases)
    try:
        badge=page.locator('#list .item[data-id="1"] .badge')
        expect(badge).to_have_text('管理员合并来源')
        expect(badge).to_have_attribute('title','管理员合并来源')
        page.locator('#list .item[data-id="1"]').click()
        expect(page.locator('#articleWrap .article-meta .badge')).to_have_text('管理员合并来源')
        if not guest:
            page.locator('.tts-speaker').click()
            page.wait_for_function('document.getElementById("ttsAudio").src.startsWith("blob:")')
            page.locator('#ttsDisc').click()
            expect(page.locator('#ttsSource')).to_contain_text('管理员合并来源')
        assert errors==[]
    finally:context.close()


def test_managed_buffer_eviction_restores_complete_seek_history(browser):
    context,page,_,calls,errors,control=setup_page(browser,{'width':390,'height':844})
    try:
        enable_stream(page,control)
        page.evaluate("""() => {
          const Native=window.MediaSource;
          window.ManagedMediaSource=class extends Native {
            addSourceBuffer(type){window.managedBuffer=super.addSourceBuffer(type);return managedBuffer;}
          };
          window.MediaSource=undefined;
        }""")
        page.locator('#list .item[data-id="1"]').click()
        page.locator('.tts-speaker').click()
        page.locator('#ttsDisc').click()
        page.wait_for_function('streamProbe.requests===1')
        page.evaluate('streamProbe.push(8)')
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','暂停')
        page.locator('#ttsPlay').click()
        page.evaluate("""async () => {
          document.getElementById('ttsAudio').currentTime=5;
          await new Promise(resolve=>{
            managedBuffer.addEventListener('updateend',resolve,{once:true});
            managedBuffer.remove(0,4);
          });
        }""")
        control['ready']=True
        page.evaluate('streamProbe.close()')
        expect(page.locator('#ttsSeek')).to_be_enabled()
        expect(page.locator('#ttsDuration')).to_have_text('01:00')
        expect(page.locator('#ttsPlay')).to_have_attribute('aria-label','播放')
        page.locator('#ttsSeek').fill('0')
        assert page.evaluate('document.getElementById("ttsAudio").currentTime')==0
        assert any('/ai/tts/audio/' in path for _,path in calls)
        assert errors==[]
    finally:context.close()
