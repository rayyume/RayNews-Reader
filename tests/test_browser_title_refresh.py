"""Browser plugin not available: verify pagination with real Chromium DOM updates."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
USER = {'id': 7, 'role': 'user', 'nickname': 'Reader', 'email': 'reader@example.test'}


@pytest.fixture
def title_page():
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(service_workers='block')
        context.add_init_script("localStorage.setItem('raynews_token','mock');localStorage.setItem('raynews_user',JSON.stringify(%s));" % json.dumps(USER))
        control = {'pending': [], 'hold_first': False, 'revision': 0, 'titles': {}, 'requests': [], 'enabled': True}
        articles = [{'id': i, 'title': f'Original headline {i}', 'source': 'Example',
                     'timestamp': 1792065600-i, 'date': '2026-10-15', 'time': '12:00',
                     'body_html': f'<p>Original body {i}</p>'} for i in range(1, 91)]

        def access():
            return {'permissions': dict.fromkeys(('summary', 'translation', 'title_shortening', 'daily_digest', 'tts'), True),
                    'services': {}, 'ai_active': True, 'view_title_translation': control['enabled'],
                    'view_summary': control.get('bodies', False), 'view_translation': control.get('bodies', False), 'view_title_shortening': False,
                    'view_daily_digest': False}

        def titles(ids):
            return {'items': {str(i): {'title_translation': control['titles'].get(i, f'翻译后的新闻标题 {i}'), **control.get('results', {}).get(i, {})} for i in ids}, 'access': access()}

        def route(r):
            url = urlsplit(r.request.url)
            params = parse_qs(url.query)
            path = url.path
            data = {}
            if path == '/':
                r.fulfill(body=(ROOT/'frontend/index.html').read_text(), content_type='text/html')
                return
            if path == '/auth/me':
                data = {'user': USER}
            elif path == '/settings':
                data = {'access': access()}
            elif path == '/api/news':
                p = int(params.get('page', ['1'])[0])
                data = {'items': articles[(p-1)*30:p*30], 'page': p, 'size': 30, 'total': 90}
            elif path.startswith('/api/news/') and path.rsplit('/', 1)[-1].isdigit():
                data = articles[int(path.rsplit('/', 1)[-1])-1]
            elif path == '/ai/results':
                assert params.get('fields') == ['titles']
                ids = list(map(int, params['ids'][0].split(',')))
                control['requests'].append(ids)
                if control['hold_first'] or any(i > 30 for i in ids):
                    control['pending'].append((r, ids))
                    return
                data = titles(ids)
            elif path.startswith('/ai/result/'):
                data = titles([int(path.rsplit('/', 1)[-1])])['items'][path.rsplit('/', 1)[-1]]
            elif path == '/ai/result-updates':
                data = {'items': [{'id': 32}] if control['revision'] else [],
                        'cursor': f'epoch|{control["revision"]}', 'has_more': False, 'access': access()}
            elif path == '/ai/translation-updates':
                data = {'items': [], 'cursor': '2026-10-15 12:00:00.000|0'}
            elif path in ('/sources', '/api/sources'):
                data = {'sources': [], 'categories': ['News', 'Tech'],
                        'category_names': {'News': '政经', 'Tech': '科技'}}
            elif path.endswith(('.png', '.ico')):
                asset = ROOT/'frontend'/path.lstrip('/')
                r.fulfill(body=asset.read_bytes(), content_type='image/png')
                return
            r.fulfill(json=data)

        context.route('**/*', route)
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)

        def release(predicate=lambda ids: True):
            for r, ids in control['pending'][:]:
                if predicate(ids):
                    r.fulfill(json=titles(ids))
                    control['pending'].remove((r, ids))

        yield page, control, release
        assert errors == []
        context.close()
        browser.close()


@pytest.mark.parametrize('width,height', [(1280, 800), (390, 844)])
def test_page_first_paint_uses_titles_and_open_return_keeps_cards(title_page, width, height, tmp_path):
    page, control, release = title_page
    page.set_viewport_size({'width': width, 'height': height})
    page.goto('http://raynews.test/')
    assert 'RayNews' in page.title()
    expect(page.locator('#list .item-title').first).to_have_text('翻译后的新闻标题 1')
    page.wait_for_function('titleReadsInFlight.has(31)')
    page.evaluate('''() => {
      window.firstPageTwoTitles = null;
      new MutationObserver(() => {
        if (!window.firstPageTwoTitles && document.querySelector('#list .item')?.dataset.id === '31')
          window.firstPageTwoTitles = [...document.querySelectorAll('#list .item-title')].map(el => el.textContent);
      }).observe(document.getElementById('list'), {childList:true, subtree:true});
    }''')
    page.get_by_role('button', name='下一页', exact=True).click()
    page.wait_for_function('pageNavigationPending')
    assert page.evaluate('currentPage') == 1
    release(lambda ids: 31 in ids)
    page.wait_for_function('currentPage === 2 && !pageNavigationPending')
    assert page.evaluate('window.firstPageTwoTitles') == [f'翻译后的新闻标题 {i}' for i in range(31, 61)]
    assert sum(31 in ids for ids in control['requests']) == 1
    page.evaluate('window.cardsBefore = [...document.querySelectorAll("#list .item")]; window.titleBefore = document.querySelector("#list .item-title")')
    page.locator('#list .item[data-id="31"]').click()
    expect(page.locator('#articleBody')).to_contain_text('Original body 31')
    page.evaluate('closeArticle()')
    page.wait_for_function('!document.getElementById("overlay").classList.contains("open")')
    page.evaluate('loadUserSettings()')
    assert page.evaluate('window.cardsBefore.every((node, i) => node === document.querySelectorAll("#list .item")[i])')
    assert page.evaluate('window.titleBefore === document.querySelector("#list .item-title")')

    control['titles'][32] = '更新后的新闻标题 32'
    control['revision'] = 1
    page.evaluate('void pollAIResultUpdates(true)')
    page.wait_for_function('pendingTitleReads.has(32) && titleReadsInFlight.has(32)')
    expect(page.locator('#list .item[data-id="32"] .item-title')).to_have_text('翻译后的新闻标题 32')
    release(lambda ids: 32 in ids)
    expect(page.locator('#list .item[data-id="32"] .item-title')).to_have_text('更新后的新闻标题 32')
    assert page.evaluate('window.cardsBefore.every((node, i) => node === document.querySelectorAll("#list .item")[i])')
    page.screenshot(path=str(tmp_path/f'translated-list-{width}.png'))


def test_late_page_revalidation_warms_cache_without_replacing_visible_cards(title_page, tmp_path):
    page, control, release = title_page
    control['enabled'] = False
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto('http://raynews.test/')
    page.wait_for_function("pageMemoryBuffer.has(newsPageCacheKey(2, 'all'))")
    delayed = []

    def hold_page_two(route):
        if parse_qs(urlsplit(route.request.url).query).get('page') == ['2']:
            delayed.append(route)
        else:
            route.fallback()

    page.route('**/api/news?*', hold_page_two)
    page.get_by_role('button', name='下一页', exact=True).click()
    expect(page.locator('#list .item').first).to_have_attribute('data-id', '31')
    page.wait_for_function("currentPage === 2 && !pageNavigationPending")
    assert len(delayed) == 1
    page.evaluate("window.beforeLateResponse = document.querySelector('#list .item')")
    delayed[0].fulfill(json={'page': 2, 'total': 90, 'items': [
        {'id': 991, 'title': '新的缓存页面', 'source': 'Example', 'timestamp': 1792065800}
    ]})
    page.wait_for_function("pageMemoryBuffer.get(newsPageCacheKey(2, 'all')).data.items[0].id === 991")
    assert page.evaluate("window.beforeLateResponse === document.querySelector('#list .item')")
    page.evaluate("pendingNewItems = [{id: 991}]; pendingNewArticleCount = 1; lastUserActivityAt = 0")
    page.evaluate("showLatestAfterIdle()")
    assert page.evaluate("currentPage") == 2
    expect(page.locator('#list .item').first).to_have_attribute('data-id', '31')
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(tmp_path / 'stable-page-2.png'))


def install_swipe_probe(page):
    page.evaluate("""() => {
      window.categorySweeps = [];
      document.getElementById('topCatBar').addEventListener('animationstart', event => {
        if (event.animationName === 'category-sweep') categorySweeps.push(event.target.dataset.f);
      });
      window.swipeCategory = (x, endX, y, endY, selector = '#list .item') => {
        const target = document.querySelector(selector);
        return [['touchstart', x, y], ['touchmove', endX, endY], ['touchend', endX, endY]].map(([type, clientX, clientY]) => {
          const point = new Touch({target, identifier:7, clientX, clientY});
          const handled = !target.dispatchEvent(new TouchEvent(type, {bubbles:true, cancelable:true,
            touches:type === 'touchend' ? [] : [point], changedTouches:[point]}));
          if (type === 'touchmove') window.listDrag = document.getElementById('list').style.transform;
          return handled;
        });
      };
    }""")


@pytest.mark.parametrize("standalone,extra", [(False, 0), (True, 16)])
def test_home_safe_area_and_glass_rims(title_page, standalone, extra):
    page, control, _ = title_page
    control["enabled"] = False
    page.set_viewport_size({"width": 440, "height": 956})
    page.add_init_script(f"Object.defineProperty(navigator, 'standalone', {{value: {str(standalone).lower()}}})")
    page.goto("http://raynews.test/")
    expect(page.locator("#list .item").first).to_be_visible()
    page.add_style_tag(content=":root{--safe-top:62px}")
    top = 62 + extra
    assert page.locator(".header-inner").bounding_box()["y"] == top
    logo = page.locator(".logo-icon img")
    logo.evaluate("img => img.decode()")
    assert logo.evaluate("img => img.naturalWidth >= img.clientWidth * 3 && img.naturalHeight >= img.clientHeight * 3")
    bar = page.locator("#topCatBar")
    assert bar.bounding_box()["y"] == top + 57
    assert bar.bounding_box()["height"] == 36
    expect(bar).to_have_css("border-top-width", "0px")
    expect(bar).to_have_css("padding-left", "4px")
    assert bar.locator(".topcat-btn").evaluate_all(
        "tabs => tabs.length > 0 && tabs.every(tab => getComputedStyle(tab,'::before').content === 'none')"
    )
    scroll = page.locator("#scrollTopBtn")
    expect(scroll).to_have_css("border-radius", "50%")
    box = scroll.bounding_box()
    assert box["width"] == box["height"] == 44
    assert box["x"] + box["width"] < 440
    shadow = bar.evaluate("el => getComputedStyle(el).boxShadow")
    assert "inset" in shadow
    expect(page.locator(".header-right")).to_have_css("box-shadow", shadow)
    expect(page.locator(".app")).to_have_css("padding-top", f"{top + 100}px")
    page.set_viewport_size({"width": 956, "height": 440})
    assert page.locator(".header-inner").bounding_box()["y"] == 62


def test_reader_panels_fit_small_and_landscape_viewports(title_page):
    page, control, _ = title_page
    control['enabled'] = False
    page.set_viewport_size({'width': 320, 'height': 640})
    page.route('**/notifications', lambda route: route.fulfill(json={
        'items': [{'id': 1, 'title': '每日总结 · 科技与财经新闻速览',
                   'created_at': '2026-12-16T15:30:00'}], 'unread': 1,
    }))
    page.goto('http://raynews.test/')
    expect(page.locator('#list .item').first).to_be_visible()
    page.evaluate('openNotifications()')
    expect(page.locator('.notif-item .notif-title')).to_be_visible()
    assert page.locator('#notifPanelTitle').bounding_box()['height'] < 36
    assert page.locator('.notif-item').evaluate("""item => {
        const box = sel => item.querySelector(sel).getBoundingClientRect()
        return box('.notif-time').top >= box('.notif-title').bottom &&
               box('.notif-title').right <= box('.notif-unread-action').left
    }""")
    page.set_viewport_size({'width': 844, 'height': 390})
    page.evaluate('closeNotifications();showAuth();toggleAuthMode()')
    for selector in ['.auth-panel', '#aiOverlay .ai-panel']:
        panel = page.locator(selector).bounding_box()
        assert panel['y'] >= 0 and panel['y'] + panel['height'] <= 390
        if selector == '.auth-panel':
            page.evaluate("closeAuth();openSettings();switchSettingsTab('ai')")


@pytest.mark.parametrize('standalone', [False, True])
def test_home_swipe_switches_categories_and_reserves_browser_edges(title_page, tmp_path, standalone):
    page, control, _ = title_page
    control['enabled'] = False
    page.set_viewport_size({'width': 430, 'height': 932})
    page.add_init_script(f"Object.defineProperty(navigator, 'standalone', {{value: {str(standalone).lower()}}})")
    page.goto('http://raynews.test/')
    expect(page.locator('#list .item').first).to_be_visible()
    page.wait_for_function("CATEGORY_ORDER[0] === 'News'")
    initial_length = page.evaluate('history.length')
    assert page.evaluate("document.documentElement.classList.contains('home-gestures')") == standalone
    if standalone:
        assert page.evaluate("getComputedStyle(document.querySelector('.header')).backdropFilter") == 'none'
        assert page.evaluate("getComputedStyle(document.querySelector('.header')).backgroundColor") == page.evaluate(
            "getComputedStyle(document.documentElement).backgroundColor"
        )
    install_swipe_probe(page)
    assert page.evaluate('swipeCategory(425, 385, 250, 258)') == [False, standalone, standalone]
    if not standalone:
        assert page.evaluate('swipeCategory(5, 320, 250, 248)') == [False] * 3
        expect(page.locator('#topCatBar .active')).to_have_text('All')
        page.evaluate("swipeCategory(325, 285, 250, 258, 'body')")
    assert page.evaluate("listDrag.startsWith('translateX(-')")
    expect(page.locator('#topCatBar .active')).to_have_text('政经')
    page.wait_for_function("categorySweeps.includes('cat:News') && !pageNavigationPending")
    assert page.evaluate('history.length') == initial_length
    assert 'category=News' in page.url
    page.evaluate('swipeCategory(150, 161, 250, 480)')
    expect(page.locator('#topCatBar .active')).to_have_text('政经')
    page.screenshot(path=str(tmp_path / ('category-mobile-pwa.png' if standalone else 'category-mobile-browser.png')))
    page.evaluate('swipeCategory(75, 320, 250, 248)')
    expect(page.locator('#topCatBar .active')).to_have_text('All')
    assert page.evaluate('history.length') == initial_length


@pytest.mark.parametrize("wheel", [False, True])
def test_horizontal_navigation_switches_before_response_and_accepts_next_gesture(title_page, wheel, tmp_path):
    page, control, release = title_page
    page.set_viewport_size({'width': 1280 if wheel else 430, 'height': 932})
    page.goto('http://raynews.test/')
    page.wait_for_function("pageMemoryBuffer.has(newsPageCacheKey(1, 'cat:News'))")
    page.evaluate("async () => { pageMemoryBuffer.clear(); await clearCachedNewsPages(); window.scrollTo(0, 670); }")
    page.wait_for_function('scrollY >= 650')
    held = {}

    def route(request):
        query = parse_qs(urlsplit(request.request.url).query)
        category = query.get('category', [''])[0]
        if query.get('page') == ['1'] and category in ('News', 'Tech'):
            held[category] = request
        else:
            request.fallback()

    page.route('**/api/news?*', route)
    install_swipe_probe(page)
    if wheel:
        page.locator('#list .item').nth(5).hover()
        page.mouse.wheel(40, 0)
    else:
        assert page.evaluate("swipeCategory(325, 285, 470, 488, '#pagination button')") == [False, True, True]
    expect(page.locator('#topCatBar .active')).to_have_text('政经')
    expect(page.locator('#list [role=status]')).to_have_text('加载中…')
    assert page.evaluate('scrollY') == 0
    assert page.evaluate("!document.getElementById('overlay').classList.contains('open')")
    page.screenshot(path=str(tmp_path / ('category-loading-wheel.png' if wheel else 'category-loading-touch.png')))
    if wheel:
        page.locator('#list [role=status]').hover()
        page.wait_for_timeout(260)
        page.mouse.wheel(40, 0)
    else:
        page.evaluate("swipeCategory(325, 285, 475, 489, '#footer')")
    expect(page.locator('#topCatBar .active')).to_have_text('科技')
    for _ in range(100):
        if 'News' in held and 'Tech' in held:
            break
        page.wait_for_timeout(20)
    held['Tech'].fulfill(json={'items': [{
        'id': 901, 'title': 'Technology headline', 'source': 'Example', 'timestamp': 1792066100
    }], 'page': 1, 'total': 1})
    expect(page.locator('#topCatBar .active')).to_have_text('科技')
    expect(page.locator('#list .item-title')).to_have_text('Technology headline')
    expect(page.locator('#topCatBar .pending')).to_have_count(0)
    held['News'].fulfill(json={'items': [], 'page': 1, 'total': 0})
    page.wait_for_function('titleReadsInFlight.has(901)')
    release(lambda ids: 901 in ids)
    expect(page.locator('#list .item-title')).to_have_text('翻译后的新闻标题 901')
    assert page.evaluate('scrollY') == 0


def test_home_horizontal_wheel_uses_cached_category_without_waiting_for_network(title_page):
    page, control, _ = title_page
    control['enabled'] = False
    page.goto('http://raynews.test/')
    page.wait_for_function("readBufferedPage(1, 'cat:News') !== null")
    held = []

    def route(request):
        if parse_qs(urlsplit(request.request.url).query).get('category') == ['News']:
            held.append(request)
        else:
            request.fallback()

    page.route('**/api/news?*', route)
    page.evaluate("""() => {
      window.wheelOnRoot = options => document.documentElement.dispatchEvent(new WheelEvent('wheel',
        {bubbles: true, cancelable: true, ...options}));
    }""")
    assert page.evaluate('wheelOnRoot({deltaY: 100})')
    expect(page.locator('#topCatBar .active')).to_have_text('All')
    assert not page.evaluate('wheelOnRoot({deltaY: 100, shiftKey: true})')
    expect(page.locator('#topCatBar .active')).to_have_text('政经')
    expect(page.locator('#list .item-title').first).to_have_text('Original headline 1')
    page.wait_for_function('!pageNavigationPending')
    assert held
    # Same-direction momentum should not skip a category, but reversing can
    # immediately move back even when the earlier calibration is still held.
    page.evaluate('wheelOnRoot({deltaX: 100})')
    expect(page.locator('#topCatBar .active')).to_have_text('政经')
    page.evaluate('wheelOnRoot({deltaX: -100})')
    expect(page.locator('#topCatBar .active')).to_have_text('All')
    expect(page.locator('#list .item-title').first).to_have_text('Original headline 1')
    page.locator('#list .item').first.hover()
    page.keyboard.down('Shift')
    page.mouse.wheel(0, 100)
    page.keyboard.up('Shift')
    expect(page.locator('#topCatBar .active')).to_have_text('政经')


@pytest.mark.parametrize('retry_control', ['category', 'button'])
def test_home_swipe_load_failure_can_retry_current_category(title_page, retry_control):
    page, control, _ = title_page
    control['enabled'] = False
    page.set_viewport_size({'width': 430, 'height': 932})
    page.goto('http://raynews.test/')
    page.wait_for_function("pageMemoryBuffer.has(newsPageCacheKey(1, 'cat:News'))")
    page.evaluate('async () => { pageMemoryBuffer.clear(); await clearCachedNewsPages(); }')
    held = []

    def route(request):
        if parse_qs(urlsplit(request.request.url).query).get('category') == ['News']:
            held.append(request)
        else:
            request.fallback()

    page.route('**/api/news?*', route)
    initial_length = page.evaluate('history.length')
    install_swipe_probe(page)
    assert page.evaluate("swipeCategory(325, 260, 700, 711, 'html')") == [False, True, True]
    expect(page.locator('#list [role=status]')).to_have_text('加载中…')
    assert held
    held.pop().fulfill(body='Invalid response', content_type='application/json')
    retry = page.get_by_role('button', name='重试', exact=True)
    expect(retry).to_be_visible()
    page.evaluate('renderList()')
    expect(retry).to_be_visible()
    category = page.locator('#topCatBar .active')
    expect(category).to_have_text('政经')
    (category if retry_control == 'category' else retry).click()
    expect(page.locator('#list [role=status]')).to_have_text('加载中…')
    assert held
    held.pop().fallback()
    expect(page.locator('#list .item-title').first).to_have_text('Original headline 1')
    expect(category).to_have_text('政经')
    assert page.evaluate('history.length') == initial_length
    assert 'category=News' in page.url


def test_touch_scrolling_does_not_latch_article_hover_and_tap_still_opens(title_page):
    page, control, _ = title_page
    control['enabled'] = False
    page.set_viewport_size({'width': 430, 'height': 932})
    page.add_init_script("Object.defineProperty(navigator, 'standalone', {value: true})")
    page.goto('http://raynews.test/')
    articles = page.locator('#list .item')
    expect(articles.first).to_be_visible()
    normal = articles.first.evaluate("el => getComputedStyle(el).backgroundColor")
    articles.first.hover()
    expect(articles.first).not_to_have_css('background-color', normal)

    touch = page.context.new_cdp_session(page)
    touch.send('Emulation.setTouchEmulationEnabled', {'enabled': True, 'maxTouchPoints': 1})
    touch.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': 210, 'y': 475}]})
    for y in (440, 395, 345, 295, 245):
        touch.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': 210, 'y': y}]})
    touch.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
    page.wait_for_function('scrollY >= 100')
    expect(page.locator('#topCatBar .active')).to_have_text('All')
    assert "#/article/" not in page.url
    assert articles.evaluate_all(
        "(items, color) => items.every(item => getComputedStyle(item).backgroundColor === color)", normal
    )
    page.evaluate('window.scrollTo(0, 0)')
    touch.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': 300, 'y': 300}]})
    for x in (285, 270, 255):
        touch.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': x, 'y': 308}]})
    touch.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
    expect(page.locator('#topCatBar .active')).to_have_text('政经')
    assert "#/article/" not in page.url
    page.wait_for_function('!pageNavigationPending && !document.querySelector("#list").getAnimations().length')
    box = articles.first.bounding_box()
    point = {'x': box['x'] + box['width'] / 2, 'y': box['y'] + box['height'] / 2}
    touch.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [point]})
    touch.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
    expect(page.locator('#articleBody')).to_contain_text('Original body 1')


def test_slow_titles_do_not_block_navigation_and_arrive_without_replacing_cards(title_page):
    page, _, release = title_page
    page.goto('http://raynews.test/')
    page.wait_for_function('titleReadsInFlight.has(31)')
    page.evaluate('void goToPage(2)')
    page.wait_for_function('currentPage === 2 && !pageNavigationPending', timeout=2500)
    expect(page.locator('#list .item-title').first).to_have_text('Original headline 31')
    page.evaluate('''async () => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      window.cardBefore = document.querySelector('#list .item');
      window.scrollTo({top:500, behavior:'instant'});
    }''')
    page.wait_for_function('window.scrollY >= 450')
    release(lambda ids: 31 in ids)
    expect(page.locator('#list .item-title').first).to_have_text('翻译后的新闻标题 31')
    assert page.evaluate('window.cardBefore === document.querySelector("#list .item")')
    assert page.evaluate('window.scrollY') >= 450


def test_next_page_titles_are_independent_of_slow_previous_batch_and_logout(title_page):
    page, control, release = title_page
    control['hold_first'] = True
    page.goto('http://raynews.test/')
    page.wait_for_function('titleReadsInFlight.has(1) && titleReadsInFlight.has(31)')
    page.evaluate('void goToPage(2)')
    release(lambda ids: 31 in ids)
    page.wait_for_function('currentPage === 2 && !pageNavigationPending')
    expect(page.locator('#list .item-title').first).to_have_text('翻译后的新闻标题 31')
    assert page.evaluate('titleReadsInFlight.has(1)')
    page.evaluate('logout()')
    release(lambda ids: 1 in ids)
    expect(page.locator('#list .item-title').first).to_have_text('Original headline 31')
    assert page.evaluate('serverTitleResults.size') == 0


def test_title_refresh_and_preference_changes_preserve_source_selection_and_favorites(title_page):
    page, control, release = title_page
    page.goto('http://raynews.test/')
    page.wait_for_function('titleReadsInFlight.has(31)')
    page.evaluate('''() => {
      authUser.role = 'admin';
      sourceArticlesState.items = [{id:31, title:'Original headline 31', source:'Example'}];
      renderSourceArticles(sourceArticlesState.items);
      document.getElementById('sourceArticlesOverlay').classList.add('open');
      renderFavorites({items:[{article_id:31, title:'Original headline 31', source:'Example'}]});
      window.sourceCheck = document.querySelector('.source-article-check[data-article-id="31"]');
      window.sourceCheck.checked = true;
      window.favoriteCard = document.querySelector('#favBody .fav-item');
    }''')
    release(lambda ids: 31 in ids)
    expect(page.locator('#sourceArticlesBody .fav-item-title')).to_have_text('翻译后的新闻标题 31')
    expect(page.locator('#favBody .fav-item-title')).to_have_text('翻译后的新闻标题 31')
    control['enabled'] = False
    page.evaluate('loadUserSettings()')
    expect(page.locator('#sourceArticlesBody .fav-item-title')).to_have_text('Original headline 31')
    expect(page.locator('#favBody .fav-item-title')).to_have_text('Original headline 31')
    assert page.evaluate('window.sourceCheck === document.querySelector(".source-article-check[data-article-id=\\"31\\"]") && window.sourceCheck.checked')
    assert page.evaluate('window.favoriteCard === document.querySelector("#favBody .fav-item")')


def test_slow_page_navigation_retains_focus_and_recovers_from_deleted_page(title_page):
    page, control, _ = title_page
    control['enabled'] = False
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto('http://raynews.test/')
    page.wait_for_function("pageMemoryBuffer.has(newsPageCacheKey(2, 'all'))")
    page.evaluate("async () => { pageMemoryBuffer.clear(); await clearCachedNewsPages(); }")
    deleted, recovered = [], []

    def hold_page(route):
        params = parse_qs(urlsplit(route.request.url).query)
        if params.get('page') == ['2']:
            deleted.append(route)
        elif params.get('page') == ['1']:
            recovered.append(route)
        else:
            route.fallback()

    page.route('**/api/news?*', hold_page)
    next_button = page.get_by_role('button', name='下一页', exact=True)
    next_button.focus()
    next_button.press('Enter')
    expect(next_button).to_be_focused()
    expect(next_button).to_be_disabled()
    expect(page.locator('#pagination [role=status]')).to_have_text('1 / 3 · 加载中…')
    expect(page.locator('#list .item')).to_have_count(30)
    for _ in range(100):
        if deleted:
            break
        page.wait_for_timeout(20)
    assert len(deleted) == 1
    deleted[0].fulfill(json={'items': [], 'page': 2, 'total': 12})
    for _ in range(100):
        if recovered:
            break
        page.wait_for_timeout(20)
    assert len(recovered) == 1
    expect(page.locator('#list .item')).to_have_count(30)
    recovered[0].fulfill(json={'page': 1, 'total': 12, 'items': [
        {'id': index, 'title': f'Remaining headline {index}', 'source': 'Example'}
        for index in range(1, 13)
    ]})
    expect(page.locator('#list .item')).to_have_count(12)
    expect(page.locator('#list')).to_be_focused()
    expect(page.locator('#list')).to_have_attribute('aria-busy', 'false')
    assert page.evaluate('currentPage') == 1
    assert 'page=2' not in page.url


def test_search_labels_cached_results_and_updates_on_reconnect(title_page):
    page, control, _ = title_page
    control['enabled'] = False
    page.goto('http://raynews.test/')
    searches = []

    def route(request):
        params = parse_qs(urlsplit(request.request.url).query)
        if params.get('q') != ['城市交通']:
            request.fallback()
            return
        searches.append(request)
        cached = len(searches) == 1
        request.fulfill(headers={'X-SW-Fallback': '1'} if cached else {}, json={
            'items': [{'id': 111, 'title': '缓存摘要' if cached else '在线搜索结果', 'source': 'Example',
                       'date': '2026-11-24', 'time': '12:05', 'timestamp': 1795512300}],
            'page': 1, 'total': 1,
        })

    page.route('**/api/news?*', route)
    page.evaluate('openSearch()')
    page.locator('#articleSearchInput').fill('城市交通')
    expect(page.locator('#searchStatus')).to_contain_text('缓存结果')
    expect(page.locator('#searchResults .item-title')).to_have_text('缓存摘要')
    expect(page.locator('#searchResults').get_by_role('button', name='重新搜索')).to_be_visible()
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(page.locator('#searchResults .item-title')).to_have_text('在线搜索结果')
    expect(page.locator('#searchStatus')).to_have_text('已显示 1 / 1 条与「城市交通」相关的新闻')
    assert len(searches) == 2


def test_category_background_refresh_waits_for_reader_to_reveal_news(title_page):
    page, control, _ = title_page
    control['enabled'] = False
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto('http://raynews.test/')
    page.wait_for_function("pageMemoryBuffer.has(newsPageCacheKey(2, 'all'))")
    page.evaluate("void selectFilter('cat:News')")
    page.wait_for_function("filter === 'cat:News' && !pageNavigationPending")
    page.evaluate("""() => {
      loadSourceCategories = async () => true;
      sourceMeta['Example'] = {category:'News', label:'Example'};
    }""")
    held = []
    cursor = 1792066000
    newest = {'id': 888, 'title': '后台新增新闻', 'source': 'Example', 'timestamp': cursor + 100}
    refreshed = {'page': 1, 'total': 91, 'items': [newest] + [
        {'id': index, 'title': f'Original headline {index}', 'source': 'Example', 'timestamp': cursor - index}
        for index in range(1, 30)
    ]}

    def route(request):
        params = parse_qs(urlsplit(request.request.url).query)
        if 'since' in params:
            request.fulfill(json={'items': [newest]})
        elif params.get('page') == ['1'] and params.get('category') == ['News']:
            if not held:
                held.append(request)
            else:
                request.fulfill(json=refreshed)
        else:
            request.fallback()

    page.route('**/api/news?*', route)
    page.evaluate(f"void loadSince({cursor})")
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(20)
    assert held
    page.evaluate('window.scrollTo(0, 720)')
    page.wait_for_function('scrollY >= 700')
    before = page.evaluate('scrollY')
    held[0].fulfill(json=refreshed)
    prompt = page.locator('#newArticlesPrompt')
    expect(prompt).to_have_class('new-articles-prompt show')
    expect(page.locator('#list .item').first).to_have_attribute('data-id', '1')
    assert page.evaluate('scrollY') == before
    prompt.click()
    expect(page.locator('#list .item').first).to_have_attribute('data-id', '888')
    expect(prompt).to_have_class('new-articles-prompt')


def test_ai_marker_requires_body_content_and_survives_title_changes(title_page):
    page, control, _ = title_page
    control.update(bodies=True, results={1: {'has_summary': True}, 2: {'has_translation': True}})
    control['titles'][1] = '澳大利亚Woolworths表示遭受网络攻击的在线购物要到2027年才能修复'
    page.set_viewport_size({'width': 320, 'height': 730})
    page.goto('http://raynews.test/')
    row = page.locator('#list .item[data-id="1"]')
    title = row.locator('.item-title')
    expect(title).to_have_text(control['titles'][1])
    row.evaluate("""el => {
      const item = news.find(item => item.id === 1)
      item.thumb = 'https://example.test/thumb.png'
      item.has_full_content = true
      item.source = 'Bloomberg'
      el.outerHTML = articleItemHtml(item)
    }""")
    for width in (320, 390, 440, 1024):
        page.set_viewport_size({'width': width, 'height': 800})
        assert row.evaluate("""el => {
          const title = el.querySelector('.item-title')
          const meta = el.querySelector('.item-meta')
          const mark = getComputedStyle(meta, '::after')
          return getComputedStyle(title, '::after').content === 'none'
            && title.scrollHeight <= title.clientHeight + 1
            && getComputedStyle(title).webkitLineClamp === 'none'
            && mark.content === '"AI"' && mark.right === '0px' && mark.bottom === '0px'
            && meta.scrollWidth <= meta.clientWidth
            && getComputedStyle(el).backgroundColor === 'rgba(0, 0, 0, 0)'
        }""")
    row.evaluate("""el => {
      userAutoSettings.view_title_translation = false
      updateArticleElement(el, news.find(item => item.id === 1))
    }""")
    expect(title).to_have_text('Original headline 1')
    expect(page.locator('#list .item-meta[data-ai-content]')).to_have_count(2)
    page.evaluate('userAutoSettings.view_summary = false; refreshAITitleViews()')
    expect(page.locator('#list .item-meta[data-ai-content]')).to_have_count(1)
    assert row.locator('.item-meta').evaluate("el => getComputedStyle(el, '::after').content") == 'none'


def test_body_markers_load_without_title_preferences_and_follow_updates(title_page):
    page, control, _ = title_page
    control.update(enabled=False, bodies=True, results={1: {'has_translation': True}})
    page.goto('http://raynews.test/')
    marks = page.locator('#list .item-meta[data-ai-content]')
    expect(marks).to_have_count(1)
    expect(page.locator('#list .item-title').first).to_have_text('Original headline 1')
    control['results'] = {2: {'has_summary': True}}
    page.evaluate('applyAIResultPage({items:[{id:1},{id:2}]})')
    expect(page.locator('#list [data-id="2"] .item-meta[data-ai-content]')).to_have_count(1)
    expect(marks).to_have_count(1)
    page.locator('#list .item[data-id="2"]').click()
    expect(page.locator('#articleBody')).to_contain_text('Original body 2')
    page.locator('#backBtn').click()
    expect(page.locator('#list .item[data-id="2"] .item-meta[data-ai-content]')).to_be_visible()
    page.evaluate('logout()')
    expect(marks).to_have_count(0)


def test_title_translation_alone_has_no_ai_marker(title_page):
    page, _, _ = title_page
    page.goto('http://raynews.test/')
    expect(page.locator('#list .item-title').first).to_have_text('翻译后的新闻标题 1')
    expect(page.locator('#list .item-meta[data-ai-content]')).to_have_count(0)
    page.locator('#list .item').first.click()
    heading = page.locator('#articleWrap h1')
    expect(heading).to_have_text('翻译后的新闻标题 1')
    assert heading.evaluate("el => getComputedStyle(el, '::after').content") == 'none'


@pytest.mark.parametrize('standalone,extra', [(True, 16), (False, 0)])
def test_reader_toolbar_clears_status_bar_during_long_article_scroll(title_page, standalone, extra):
    page, _, _ = title_page
    page.set_viewport_size({'width': 440, 'height': 956})
    page.add_init_script(f"Object.defineProperty(navigator, 'standalone', {{value: {str(standalone).lower()}}})")
    page.goto('http://raynews.test/')
    page.add_style_tag(content=':root{--safe-top:62px}')
    page.locator('#list .item').first.click()
    expect(page.locator('#articleBody')).to_contain_text('Original body')
    page.add_style_tag(content="#articleBody{min-height:3000px}")
    expect(page.locator("#overlay")).to_have_css("transform", "none")
    toolbar = page.locator('.overlay-header-inner')
    expect(toolbar).to_be_visible()
    for offset in (0, 800):
        page.locator('#overlay').evaluate('(el, y) => el.scrollTop = y', offset)
        assert page.locator("#overlay").evaluate("el => el.scrollTop") == offset
        assert toolbar.bounding_box()['y'] == 62 + extra
        for selector in ('#backBtn', '#favBtn', '#shareBtn'):
            assert page.locator(selector).bounding_box()['y'] >= 62 + extra
    page.set_viewport_size({'width': 956, 'height': 440})
    assert toolbar.bounding_box()['y'] == 62
    page.locator('#backBtn').click()
    expect(page.locator('#overlay')).not_to_have_class('overlay open')


def test_home_title_wrapping_and_reader_typography(title_page):
    page, control, _ = title_page
    control["enabled"] = False
    page.set_viewport_size({"width": 320, "height": 680})
    page.goto("http://raynews.test/")
    title = page.locator("#list .item-title").first
    expect(title).to_be_visible()
    title.evaluate("e => e.textContent = '中文长标题和 English words '.repeat(10)")
    expect(title).to_have_css("text-wrap-style", "pretty")
    assert title.evaluate("e => Math.abs(e.clientHeight - parseFloat(getComputedStyle(e).lineHeight)*2) < 1")
    expect(title).to_have_css("overflow-wrap", "normal")
    title.evaluate("e => e.textContent = 'LongUnbrokenWord'.repeat(6)")
    assert title.evaluate("e => Math.abs(e.clientHeight - parseFloat(getComputedStyle(e).lineHeight)) < 1")
    title.evaluate("e => e.setAttribute('data-expanded', '')")
    expect(title).to_have_css("overflow-wrap", "anywhere")
    assert title.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    expect(title).to_have_css("text-wrap-style", "pretty")
    assert title.evaluate("e => e.clientHeight > parseFloat(getComputedStyle(e).lineHeight)*2")
    title.click()
    body = page.locator("#articleBody")
    expect(body).to_contain_text("Original body 1")
    body.evaluate("""e => {
        const long = 'LongUnbrokenText'.repeat(12);
        e.innerHTML = `<h2>阅读体验</h2><p>第一段中文。English text. ${long}</p>
            <blockquote><p>一段引用</p></blockquote><pre><code>${long}</code></pre>
            <table><tr><th>来源</th><td>${long}</td></tr></table>
            <figure><img src="/android-chrome-192x192.png"><figcaption>图片说明</figcaption></figure>`;
    }""")
    body.locator("img").evaluate("img => img.decode()")
    expect(body.locator("blockquote")).to_have_css("font-style", "normal")
    expect(body.locator("blockquote p")).to_have_css("margin-bottom", "0px")
    for width in (320, 390, 1024):
        page.set_viewport_size({"width": width, "height": 680})
        assert body.evaluate("""e => [e, ...e.querySelectorAll('p, pre, td, figure')].every(
            node => node.scrollWidth <= node.clientWidth + 1)""")


@pytest.mark.parametrize("theme,width", [("light", 320), ("dark", 390), ("light", 1024)])
def test_notification_surfaces_and_positions(title_page, theme, width):
    page, control, _ = title_page
    control["enabled"] = False
    page.set_viewport_size({"width": width, "height": 812})
    page.emulate_media(reduced_motion="reduce")
    page.goto("http://raynews.test/")
    expect(page.locator("#list .item").first).to_be_visible()
    page.evaluate("""theme => {
        document.documentElement.dataset.theme = theme;
        document.documentElement.style.setProperty('--safe-top', '48px');
        document.documentElement.classList.add('ios-standalone');
        const prompt = document.getElementById('newArticlesPrompt');
        prompt.textContent = '有 12 篇新文章，点击查看';
        prompt.classList.add('show');
    }""", theme)

    def check_surface(selector):
        notice = page.locator(selector)
        expect(notice).to_be_visible()
        # Canvas resolves both rgb() and color-mix() results to an alpha byte.
        assert notice.evaluate("""el => {
            const ctx = document.createElement('canvas').getContext('2d');
            ctx.fillStyle = getComputedStyle(el).backgroundColor;
            ctx.fillRect(0, 0, 1, 1);
            return ctx.getImageData(0, 0, 1, 1).data[3] === 255 && el.scrollWidth <= el.clientWidth + 1;
        }""")
        box = notice.bounding_box()
        assert abs(box["x"] + box["width"] / 2 - width / 2) < 1
        return box

    prompt = page.locator("#newArticlesPrompt")
    top = check_surface("#newArticlesPrompt")["y"]
    bar = page.locator("#topCatBar").bounding_box()
    assert bar["y"] + bar["height"] < top < bar["y"] + bar["height"] + 24
    page.evaluate("showUpdateBanner()")
    expect(prompt).to_be_hidden()
    assert check_surface("#updateBanner")["y"] == top
    page.evaluate("dismissUpdateBanner()")
    expect(prompt).to_be_visible()
    page.evaluate("document.getElementById('userMenu').classList.add('open')")
    expect(prompt).to_be_hidden()
    page.evaluate("""() => {
        document.getElementById('userMenu').classList.remove('open');
        showToast('已显示缓存内容，可点击刷新查看更新');
    }""")
    toast = check_surface("#toast")
    assert toast["x"] + toast["width"] < page.locator("#scrollTopBtn").bounding_box()["x"]
    page.evaluate("""() => {
        document.body.classList.add('tts-active');
        document.getElementById('ttsDisc').hidden = false;
    }""")
    toast = check_surface("#toast")
    assert toast["x"] + toast["width"] < page.locator("#ttsDisc").bounding_box()["x"]
    page.evaluate("document.getElementById('toast').classList.remove('show')")
    for overlay, status, show in [
        ("aiOverlay", "settingsStatus", "showSettingsStatus('设置已保存')"),
        ("adminSettingsOverlay", "adminSettingsStatus", "showSettingsStatus('已生成 3 个邀请码')"),
        ("sourceArticlesOverlay", "sourceArticlesStatus", "showSourceArticlesStatus('加载失败，请重试','err')"),
    ]:
        page.evaluate("id => document.getElementById(id).classList.add('open')", overlay)
        page.evaluate(show)
        box = check_surface("#" + status)
        panel = page.locator(f"#{overlay} :is(.ai-panel,.fav-panel)").bounding_box()
        assert 15 <= panel["y"] + panel["height"] - box["y"] - box["height"] <= 18
        page.evaluate("showToast('已是最新')")
        concurrent = check_surface("#toast")
        assert concurrent["y"] + concurrent["height"] < box["y"]
        page.locator("#" + status + " button").click()
        expect(page.locator("#" + status)).to_be_hidden()
        page.evaluate("id => document.getElementById(id).classList.remove('open')", overlay)


def test_translated_search_online_offline_and_access_changes(title_page):
    page, control, release = title_page
    control["titles"].update({1: "吉利准备建造另一个工厂", 91: "吉利新车发布"})
    page.goto("http://raynews.test/")
    expect(page.locator('#list .item[data-id="1"] .item-title')).to_have_text(control["titles"][1])
    page.evaluate("""() => {
        news[0].title = 'Geely plans to build another factory';
        openSearch();
    }""")
    assert page.evaluate("searchArticles('吉利').map(item => item.id)") == [1]
    assert page.evaluate("searchArticles('GEELY').map(item => item.id)") == [1]
    queries = []

    def search(route):
        assert route.request.headers.get("authorization") == "Bearer mock"
        query = parse_qs(urlsplit(route.request.url).query)["q"][0]
        queries.append(query)
        route.fulfill(json={"items": [
            {"id": 91, "title": "Geely launches a car", "timestamp": 1792065601},
            {"id": 1, "title": "Geely plans to build another factory", "timestamp": 1792065599},
        ], "total": 2, "page": 1})

    page.route("**/ai/search?*", search)
    field = page.locator("#articleSearchInput")
    results = page.locator("#searchResults .item-title")
    field.fill("吉利")
    expect(page.locator("#searchStatus")).to_contain_text("已显示 2 / 2 条")
    for _ in range(100):
        if control["pending"]:
            break
        page.wait_for_timeout(20)
    assert control["pending"]
    release()
    expect(results).to_have_text([control["titles"][91], control["titles"][1]])
    assert queries == ["吉利"]
    page.context.set_offline(True)
    field.fill("工厂")
    expect(page.locator("#searchStatus")).to_contain_text("缓存结果")
    expect(results).to_have_text([control["titles"][1]])
    field.fill("吉利")
    expect(page.locator("#searchStatus")).to_contain_text("缓存结果")
    expect(results).to_have_text([control["titles"][91], control["titles"][1]])
    assert queries == ["吉利"]
    page.context.set_offline(False)
    expect(page.locator("#searchStatus")).to_have_text("已显示 2 / 2 条与「吉利」相关的新闻")
    control["enabled"] = False
    page.route("**/api/news?*q=*", lambda r: r.fulfill(json={"items": [], "total": 0}))
    page.evaluate("synchronizeAIAccessState({...userAutoSettings, view_title_translation:false})")
    expect(page.locator("#searchResults")).to_contain_text("未找到相关文章")
    assert page.evaluate("aiSearchPages.size") == 0
    assert page.evaluate("searchArticles('吉利').length") == 0
    page.evaluate("logout()")
    expect(field).to_have_value("")


def test_full_search_mode_and_offline_ranking(title_page):
    page, control, _ = title_page
    control["titles"][1] = "吉利扩建工厂"
    page.set_viewport_size({"width": 320, "height": 700})
    page.goto("http://raynews.test/")
    expect(page.locator('#list .item[data-id="1"] .item-title')).to_have_text(control["titles"][1])
    page.evaluate("""() => {
        news[1].title = '吉利汽车';
        news[1].timestamp += 100;
        articleBodyCache[3] = {body_html: '<p>吉利集团</p>'};
        openSearch();
    }""")
    mode = page.get_by_label("搜索范围")
    expect(mode).to_have_value("smart")
    searches = []

    def search(route):
        params = parse_qs(urlsplit(route.request.url).query)
        assert params["q"] == ["吉利"]
        full = params.get("mode") == ["full"]
        searches.append(full)
        ids = [1, 2, 3] if full else [1, 2]
        route.fulfill(json={"items": [{"id": i, "title": f"Story {i}", "search_rank": i * 2,
                                      "timestamp": i} for i in ids], "total": len(ids)})

    page.route("**/ai/search?*", search)
    page.locator("#articleSearchInput").fill("吉利")
    expect(page.locator("#searchStatus")).to_contain_text("已显示 2 / 2")
    mode.select_option("full")
    expect(page.locator("#searchStatus")).to_contain_text("已显示 3 / 3")
    assert searches == [False, True]
    assert page.locator(".search-header-inner").evaluate("e=>e.scrollWidth<=e.clientWidth")
    assert page.evaluate("searchArticles('吉利').map(item=>item.id)") == [1, 2, 3]
    page.context.set_offline(True)
    mode.select_option("smart")
    expect(page.locator("#searchStatus")).to_contain_text("缓存结果 · 已显示 2 条")
    assert page.evaluate("searchItems.map(item=>item.id)") == [1, 2]
    mode.select_option("full")
    expect(page.locator("#searchStatus")).to_contain_text("缓存结果 · 已显示 3 条")
    assert page.evaluate("searchItems.map(item=>item.id)") == [1, 2, 3]
    assert searches == [False, True]
