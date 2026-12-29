"""TTS provider contract, listening text, authorization and disposable spool."""
import base64
import json
import sqlite3
import subprocess
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

import ai_access
import models
import tts_cache
import tts_preparation
import tts_routes
import tts_service
import web_server
from tts_service import TTSError, listening_text

MP3 = b"ID3" + b"\x00" * 64
ENGLISH_TITLE = 'A detailed original English headline about changing transportation in modern cities'
ENGLISH_BODY = 'The original English article describes new transportation technology.'
FULL_CHINESE_TITLE = '一篇详细介绍现代城市交通技术及其影响的完整中文译名'
SHORT_CHINESE_TITLE = '城市交通新技术'
CHINESE_BODY = '已经翻译完成的中文正文，保留具体数字 1.3%。'
CHINESE_SPOKEN = '已经翻译完成的中文正文，保留具体数字 百分之一点三。'


@pytest.fixture
def app(tmp_path, monkeypatch):
    models.close_db()
    monkeypatch.setattr(models, 'DB_FILE', tmp_path / 'accounts.db')
    monkeypatch.setattr(web_server, 'NEWS_DB', str(tmp_path / 'news.db'))
    monkeypatch.setattr(tts_service, 'assert_ai_endpoint_url', lambda url: url)
    models.get_db()
    admin = models.create_user('admin@tts.test', 'pw', 'Admin', 'admin')['id']
    user = models.create_user('user@tts.test', 'pw', 'Reader')['id']
    with sqlite3.connect(web_server.NEWS_DB) as db:
        db.execute('CREATE TABLE articles(id INTEGER PRIMARY KEY,title TEXT,original_title TEXT,title_source TEXT,body_html TEXT,source TEXT,thumb TEXT,date TEXT,time TEXT,has_full_content INTEGER)')
        db.execute("INSERT INTO articles VALUES(1,'原始标题','旧快照',NULL,'<h1>原始标题</h1><p>正文包含 1.3% 的增长。</p>','科技观察','','2026-10-20','09:30',1)")
        db.execute("INSERT INTO articles VALUES(2,'第二篇',NULL,NULL,'<p>第二篇正文。</p>','科技观察','','2026-10-20','09:31',0)")
    assert web_server._init_ai_results_table()
    cache = tts_cache.TTSCache(tmp_path / 'spool')
    monkeypatch.setattr(cache, '_clean_loop', lambda: None)
    monkeypatch.setattr(tts_routes, 'cache', cache)
    monkeypatch.setattr(tts_cache, 'cache', cache)
    monkeypatch.setattr(tts_cache, 'synthesize', lambda config, text, target, **kw: target.write_bytes(MP3))
    headers = lambda uid: {'Authorization': 'Bearer ' + web_server.create_token(uid, 'admin' if uid == admin else 'user')}
    client = web_server.app.test_client()
    yield client, headers(admin), headers(user), user, cache
    cache.pool.shutdown(wait=True)
    models.close_db()


def enable(client, admin, user):
    response = client.put('/admin/tts-config', headers=admin, json={
        'enabled':True,'endpoint':'https://tts.example.test/v1','username':'reader','password':'secret'})
    assert response.status_code == 200
    ai_access.set_permissions(user, {'tts':True})
    models.set_user_settings(user, view_tts=1)


@pytest.fixture(scope="module")
def preview_mp3(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required for voice preview")
    path = tmp_path_factory.mktemp("preview") / "sample.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
                    "-c:a", "libmp3lame", str(path)], check=True)
    return path.read_bytes()


def test_podcast_voice_is_independent_and_test_never_creates_an_episode(app, monkeypatch, tmp_path, preview_mp3):
    client, admin, reader, user, _ = app
    monkeypatch.setattr(web_server, 'DATA_DIR', str(tmp_path))
    enable(client, admin, user)
    route = '/admin/podcast/tts-config'
    test = '/admin/podcast/test'
    assert client.get(route, headers=reader).status_code == 403
    assert client.post(test, headers=reader).status_code == 403
    assert not client.get(route, headers=admin).json['available']
    assert client.get(route, headers=admin).json['speed'] == 1.23
    assert client.get(route, headers=admin).json['voice'] == 'zf_001(0.30)+zf_022(0.45)+zf_026(0.25)'
    assert tts_service.get_config()['speed'] == 1.23
    assert client.post(test, headers=admin).status_code == 409

    saved = client.put(route, headers=admin, json={
        'endpoint':'https://podcast-tts.example.test/v1', 'auth_type':'authorization',
        'authorization':'Bearer podcast-test', 'voice':'zf_001(0.7)+zf_022(0.3)', 'speed':1.25,
    })
    assert saved.status_code == 200 and saved.json['available'] and saved.json['has_authorization']
    assert {'authorization', 'password', 'revision'}.isdisjoint(saved.json)
    assert tts_service.get_config()['endpoint'] == 'https://tts.example.test/v1'
    assert tts_service.get_config()['password'] == 'secret'
    assert web_server._podcast_voice_config()['speed'] == 1.25
    assert web_server._podcast_voice_config()['authorization'] == 'Bearer podcast-test'

    def sample(config, text, target, **_kwargs):
        assert config['endpoint'] == 'https://podcast-tts.example.test/v1'
        assert config['authorization'] == 'Bearer podcast-test'
        assert config['speed'] == 1.25 and '测试' in text
        assert text.endswith("接下来一起回顾过去二十四小时全球新闻资讯，听听过去一天发生了什么。")
        target.write_bytes(preview_mp3)

    monkeypatch.setattr(tts_service, 'synthesize', sample)
    response = client.post(test, headers=admin)
    assert response.data == preview_mp3 and response.mimetype == 'audio/mpeg'
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert client.get('/admin/podcast/episodes', headers=admin).json == {'episodes': []}


def ready(cache, job_id):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        job = cache.get(job_id)
        if job['status'] not in {'queued','generating'}:
            return job
        time.sleep(.005)
    pytest.fail('TTS worker did not finish')


def test_only_last_listener_cancels_a_shared_job(app, monkeypatch):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    other_id = models.create_user('other@tts.test', 'pw', 'Other')['id']
    ai_access.set_permissions(other_id, {'tts': True})
    models.set_user_settings(other_id, view_tts=1)
    other = {'Authorization': 'Bearer ' + web_server.create_token(other_id, 'user')}
    first_claim = '1' * 32
    second_claim = '2' * 32
    late_claim = '3' * 32
    upstream_started = threading.Event()
    upstream_aborted = threading.Event()

    def synthesize(config, text, path, *, cancel_scope, **kwargs):
        if '原始标题' in text:
            with cancel_scope(upstream_aborted.set):
                upstream_started.set()
                assert upstream_aborted.wait(5)
            raise TTSError('TTS_EXPIRED', '朗读已停止', 410)
        path.write_bytes(MP3)

    monkeypatch.setattr(tts_cache, 'synthesize', synthesize)
    start = lambda article, account, claim: client.post(f'/ai/tts/{article}', headers={**account, 'X-TTS-Listener': claim})
    stop = lambda account, claim: client.delete('/ai/tts/listeners/' + claim, headers=account)
    assert stop({}, late_claim).status_code == 401
    assert stop(headers, late_claim).status_code == 204
    assert start(1, headers, late_claim).json['code'] == 'TTS_EXPIRED'
    job = start(1, headers, first_claim).json['id']
    assert upstream_started.wait(3)
    assert start(1, other, second_claim).json['id'] == job

    assert stop(other, first_claim).status_code == 204
    assert start(2, headers, late_claim).json['code'] == 'TTS_EXPIRED'
    assert start(2, headers, '4' * 32).json['code'] == 'TTS_BUSY'
    assert stop(headers, first_claim).status_code == 204
    assert not upstream_aborted.is_set()
    assert cache.get(job)['status'] == 'generating'
    next_job = start(2, headers, '4' * 32).json['id']
    assert ready(cache, next_job)['status'] == 'ready'
    assert stop(headers, '4' * 32).status_code == 204
    assert cache.get(next_job)['status'] == 'ready'

    assert stop(other, second_claim).status_code == 204
    assert upstream_aborted.wait(3)
    with pytest.raises(TTSError, match='语音已过期'):
        cache.get(job)


def test_switch_releases_single_worker_before_provider_sends_headers(tmp_path, monkeypatch):
    first_request = threading.Event()
    finish = threading.Event()

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if payload['input'] == '第一篇':
                first_request.set()
                finish.wait(5)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'audio/mpeg')
            self.send_header('Content-Length', str(len(MP3)))
            self.end_headers()
            self.wfile.write(MP3)

    monkeypatch.setenv('AI_ALLOW_PRIVATE_ENDPOINTS', 'true')
    monkeypatch.delenv('HTTP_PROXY', raising=False)
    cache = tts_cache.TTSCache(tmp_path, workers=1, max_bytes=64 * 1024 * 1024)
    monkeypatch.setattr(cache, '_clean_loop', lambda: None)
    with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider:
        config = {**tts_service.DEFAULT_CONFIG, 'enabled': True, 'revision': 'audio',
                  'endpoint': f'http://127.0.0.1:{provider.server_port}/v1', 'username': 'reader', 'password': 'test'}
        server = threading.Thread(target=provider.serve_forever, daemon=True)
        server.start()
        try:
            cache.request(1, 7, config, '第一篇', False, listener='a' * 32)
            assert first_request.wait(3)
            cache.stop_listener(7, 'a' * 32)
            next_job = cache.request(2, 7, config, '第二篇', False, listener='b' * 32)
            assert ready(cache, next_job['id'])['status'] == 'ready'
        finally:
            finish.set()
            provider.shutdown()
            server.join(3)
            cache.pool.shutdown(wait=True)


def test_new_tts_config_requires_own_endpoint_and_username(app):
    client, admin, _, _, _ = app
    assert tts_service.DEFAULT_CONFIG['endpoint'] == ''
    assert tts_service.DEFAULT_CONFIG['username'] == ''
    assert client.put('/admin/tts-config', headers=admin,
                      json={'enabled':True,'password':'secret'}).status_code == 400
    assert client.put('/admin/tts-config', headers=admin,
                      json={'enabled':False,'voice':'zf_094'}).status_code == 200


def test_tts_capacity_and_workers_can_be_configured(tmp_path, monkeypatch):
    monkeypatch.setenv('TTS_CACHE_MAX_MB', '128')
    monkeypatch.setenv('TTS_WORKERS', '4')
    cache = tts_cache.TTSCache(tmp_path / 'spool')
    assert cache.max_bytes == 128 * 1024 * 1024
    assert cache.pool._max_workers == 4
    cache.pool.shutdown()


def test_listening_text_preserves_facts_and_removes_reading_noise():
    text, summary = listening_text('新闻标题', '''
      <h1>新闻标题</h1><script>evil()</script><style>red</style>
      <p>据<a href="https://example.test/story">路透社</a>报道，营收增长 <strong>1.3%</strong>，型号为 GPT-4.1。</p>
      <figure><img src="https://image.test/photo.jpg" alt="不要读图片"><figcaption>图源：摄影师</figcaption></figure>
      <p><a href="https://example.test">点击查看原文</a> https://example.test/path</p>
      <ul><li>第一项事实</li><li>第二项事实</li></ul><pre>secret code()</pre>
      <p>引述：“这不是增长。”<sup><a href="#note">1</a></sup></p>
      ''', '**摘要**：核心事实[1]。')
    assert summary
    assert text.count('新闻标题') == 1
    assert text.index('内容摘要') < text.index('核心事实') < text.index('以下是正文') < text.index('据路透社报道')
    for noise in ['https', 'evil', 'red', '不要读图片', '摄影师', '点击查看', '[1]', '**', 'secret code']:
        assert noise not in text
    for fact in ['1.3%', 'GPT-4.1', '这不是增长', '第一项事实。', '第二项事实。', '此处包含代码']:
        assert fact in text


def test_table_markdown_and_empty_content():
    text, _ = listening_text('标题', '<table><tr><td>营收</td><td>10 亿元</td></tr></table>')
    assert '营收，10 亿元。' in text
    text, _ = listening_text('标题', '<table><tr><td>A</td><td>B</td><td>C</td></tr></table>\n![图片](x.jpg)\n[机构](https://x.test)')
    assert '详细数据见原文表格' in text and '机构' in text and '图片' not in text
    with pytest.raises(TTSError, match='暂无可供'):
        listening_text('标题', '<img src="x">', '已有摘要也不能冒充全文')


def test_chinese_reading_normalizes_years_and_pauses_without_changing_quantities():
    text, _ = listening_text(
        '2027 年展望',
        '<h1>2027年展望</h1><p>２０２６—２０２７ 年计划 —— 2 月 8 日发布。</p>'
        '<ul><li>投资 2027 亿元</li><li>增幅 1.3%，型号 GPT-4.1。</li></ul>',
    )
    assert text.count('二零二七年展望') == 1
    assert '二零二六年至二零二七年计划，2月8日发布。' in text
    assert '2027 亿元。\n\n增幅 1.3%，型号 GPT-4.1。' in text


def test_daily_digest_audio_checks_permissions_and_reports_spool_usage(app, monkeypatch):
    client, admin, user_headers, user, cache = app
    enable(client, admin, user)
    day = '2026-10-20'
    route = '/ai/tts/daily-summary/' + day
    content = '## 科技\n1. **芯片发布：** 2027 年上市。 [🔗](https://example.test/news)'
    assert web_server._save_daily_summary_global_cache(day, content, 1, {})
    assert client.post(route, headers=user_headers).status_code == 403
    ai_access.set_permissions(user, {'daily_digest': True})
    models.set_user_settings(user, view_daily_digest=1)
    spoken = []

    def synthesize(config, text, target, **kwargs):
        spoken.append(text)
        target.write_bytes(MP3)

    monkeypatch.setattr(tts_cache, 'synthesize', synthesize)
    response = client.post(route, headers=user_headers)
    assert response.status_code in {200, 202}
    job = response.json['id']
    assert ready(cache, job)['status'] == 'ready'
    assert '科技。\n\n芯片发布： 二零二七年上市。' in spoken[0]
    assert 'https' not in spoken[0]
    assert client.post(route, headers=user_headers).json['id'] == job
    stats = client.get('/admin/server-stats', headers=admin).json['tts_cache']
    assert stats['used_bytes'] == len(MP3) and stats['count'] == 1
    assert stats['max_bytes'] == cache.max_bytes
    assert client.get(f'/ai/tts/audio/{job}', headers=user_headers).data == MP3
    assert web_server._save_daily_summary_global_cache(day, '新版日报。', 1, {})
    assert client.get(f'/ai/tts/jobs/{job}', headers=user_headers).status_code == 410
    ai_access.set_permissions(user, {'daily_digest': False})
    assert client.get(f'/ai/tts/stream/{job}', headers=user_headers).status_code == 403


@pytest.mark.parametrize("digest", [False, True])
def test_tts_uses_contextual_ai_edits_without_rewriting_figures(app, monkeypatch, digest):
    client, admin, user_headers, user, cache = app
    enable(client, admin, user)
    models.set_system_ai_config(enabled=True, api_key="mock-key", model="mock-model")
    body = "委员会听取了两项提案随后宣布 FDA 已批准项目，增长 1.3%。"
    if digest:
        ai_access.set_permissions(user, {'daily_digest': True})
        models.set_user_settings(user, view_daily_digest=1)
        assert web_server._save_daily_summary_global_cache("2026-10-20", body, 1, {})
        path = "/ai/tts/daily-summary/2026-10-20"
    else:
        with sqlite3.connect(web_server.NEWS_DB) as db:
            db.execute("UPDATE articles SET body_html=? WHERE id=1", (f"<p>{body}</p>",))
        path = "/ai/tts/1"
    calls, spoken = [], []

    def chat(service, messages, **kwargs):
        calls.append(json.loads(messages[1]["content"]))
        segment = next(item["segment"] for item in calls[0]["segments"] if item["text"] == body)
        return json.dumps({"edits": [
            {"kind": "pause", "segment": segment, "original": "两项提案随后宣布", "after": 4},
            {"kind": "reading", "segment": segment, "original": "FDA", "spoken": "F D A"},
            {"kind": "reading", "segment": segment, "original": "1.3%", "spoken": "百分之13"},
            {"kind": "reading", "segment": segment, "original": "missing", "spoken": "忽略正文"},
        ]}, ensure_ascii=False)

    def synthesize(config, text, path, **kwargs):
        spoken.append(text)
        path.write_bytes(MP3)

    monkeypatch.setattr(tts_preparation.AIService, "chat", chat)
    # Simulate an already completed annotation, independent of thread scheduling.
    submit = tts_preparation.speech_preparation.submit
    def cached(*args):
        task = submit(*args)
        task.result(timeout=2)
        return task
    monkeypatch.setattr(tts_preparation.speech_preparation, "submit", cached)
    monkeypatch.setattr(tts_cache, "synthesize", synthesize)
    job = client.post(path, headers=user_headers).json["id"]
    assert ready(cache, job)["status"] == "ready"
    assert "两项提案，随后宣布 F D A 已批准项目，增长 百分之一点三。" in spoken[0]
    assert client.get(f'/ai/tts/jobs/{job}', headers=user_headers).json["preprocessing"] == "ai"
    assert client.post(path, headers=user_headers).json["id"] == job
    assert len(calls) == 1 and len(spoken) == 1


@pytest.mark.parametrize("unavailable", ["disabled", "failed", "slow"])
def test_tts_keeps_rule_audio_available_when_ai_cannot_answer(app, monkeypatch, unavailable):
    client, admin, user_headers, user, cache = app
    enable(client, admin, user)
    models.set_system_ai_config(enabled=unavailable != "disabled", api_key="mock-key", model="mock-model")
    release = threading.Event()
    calls, spoken = [], []

    def prepare(text, config, language, context):
        calls.append(text)
        if unavailable == "failed":
            raise TimeoutError
        assert release.wait(3)
        return text.replace("正文包含", "正文，包含")

    def synthesize(config, text, path, **kwargs):
        spoken.append(text)
        path.write_bytes(MP3)

    monkeypatch.setattr(tts_preparation, "prepare", prepare)
    monkeypatch.setattr(tts_cache, "synthesize", synthesize)
    try:
        job = client.post('/ai/tts/1', headers=user_headers).json["id"]
        first = ready(cache, job)
        assert first["status"] == "ready" and first["preprocessing"] == "rules"
        assert "正文包含" in spoken[0]
        assert len(calls) == (0 if unavailable == "disabled" else 1)
        if unavailable == "slow":
            release.set()
            until = time.monotonic() + 2
            key = tts_preparation.speech_preparation.key(
                web_server.NEWS_DB + ":1", calls[0], models.get_system_ai_config(), "z",
            )
            while time.monotonic() < until and tts_preparation.speech_preparation.ready(key) is None:
                time.sleep(.005)
            assert tts_preparation.speech_preparation.ready(key) is not None
            monkeypatch.setattr(tts_cache, "reading_segments", lambda _: pytest.fail("cache hit replanned"))
            replay = client.post('/ai/tts/1', headers=user_headers).json["id"]
            assert replay == job and len(spoken) == 1 and len(calls) == 1
            assert client.get(f'/ai/tts/audio/{job}', headers=user_headers).data == MP3
    finally:
        release.set()


@pytest.mark.parametrize("tail", ["文" * 630, "文" * 631, "文" * 690, "文" * 691,
                                  "文" * 657 + "。", "文" * 655 + "。  "])
def test_speech_segments_preserve_text_without_empty_tail(tail):
    text = "文" * 150 + tail
    segments = [value for value, _ in tts_preparation.speech_segments(text)]
    assert all(segment.strip() for segment in segments)
    assert "".join(segments) == text


@pytest.mark.parametrize("original", ["3.5%", "３．５％"])
def test_percent_reading_preserves_numeric_value_at_either_width(original):
    assert tts_preparation._reading(original, "百分之3.5")
    assert not tts_preparation._reading(original, "百分之3.6")
    assert not tts_preparation._reading(original, "3.5")


def test_long_tts_prepares_ahead_and_streams_multiple_segments_as_one_mp3(app, monkeypatch):
    client, admin, user_headers, user, cache = app
    enable(client, admin, user)
    models.set_system_ai_config(enabled=True, api_key="mock-key", model="mock-model")
    paragraphs = [f"第{index}段，委员会介绍了城市交通项目的进展并公布了下一阶段安排。" for index in range(18)]
    body = "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
    with sqlite3.connect(web_server.NEWS_DB) as db:
        db.execute("UPDATE articles SET body_html=? WHERE id=1", (body,))
    plain, _ = listening_text("原始标题", body)
    expected = [part for i, (text, _) in enumerate(tts_preparation.speech_segments(plain))
                for part in tts_preparation.synthesis_parts(
                    text if not i else text.replace("委员会介绍", "委员会，介绍"), first=i == 0)]
    assert all(segment.strip() for segment in expected)
    assert len(expected) > 1 and "".join(expected).replace("委员会，介绍", "委员会介绍") == plain

    later_prepared = threading.Event()
    release = threading.Event()
    spoken = []
    mp3_frame = b"\xff\xfb\x90\xc0" + b"\0" * 413
    id3 = b"ID3\x04\0\0\0\0\0\0"
    xing = mp3_frame[:21] + b"Xing" + mp3_frame[25:]

    def prepare(text, config, language, context):
        if context:
            assert "段" in context
            later_prepared.set()
        else:
            assert release.wait(3)
        return text.replace("委员会介绍", "委员会，介绍")

    def synthesize(config, text, target, **kwargs):
        spoken.append(text)
        emit = kwargs["write_audio"]
        emit(id3[:5])
        emit(id3[5:] + xing + mp3_frame)
        if len(spoken) == 1:
            assert later_prepared.wait(2)
            assert release.wait(3)
        emit(mp3_frame + b"TAG" + b"\0" * 125)

    monkeypatch.setattr(tts_preparation, "prepare", prepare)
    monkeypatch.setattr(tts_cache, "synthesize", synthesize)
    response = client.post("/ai/tts/1", headers=user_headers)
    assert response.json["segmented"] is True
    job = response.json["id"]
    try:
        stream = client.get(response.json["stream_url"], headers=user_headers, buffered=False)
        chunks = iter(stream.response)
        assert next(chunks) == mp3_frame
        assert cache.get(job)["status"] == "generating" and len(spoken) == 1
        assert later_prepared.wait(2)
        release.set()
        streamed = mp3_frame + b"".join(chunks)
        assert streamed == mp3_frame * (2 * len(expected))
        assert len(spoken) == len(expected)
        assert spoken[:2] == expected[:2]
        assert ready(cache, job)["preprocessing"] == "ai"
        assert client.get(response.json["stream_url"], headers=user_headers).data == streamed
    finally:
        release.set()


def test_config_is_admin_only_secrets_preserved_and_auth_modes_exclusive(app):
    client, admin, headers, user, _ = app
    assert client.get('/admin/tts-config', headers=headers).status_code == 403
    response = client.put('/admin/tts-config', headers=admin, json={
        'enabled':True,'endpoint':'https://tts.example.test/v1','username':'reader','password':'private-password'})
    assert response.status_code == 200
    assert response.json['has_password'] and 'password' not in response.json and 'authorization' not in response.json
    assert response.headers['Cache-Control'] == 'private, no-store'
    client.put('/admin/tts-config', headers=admin, json={'password':'','speed':1.1})
    assert tts_service.get_config()['password'] == 'private-password'
    response = client.put('/admin/tts-config', headers=admin, json={'auth_type':'authorization','authorization':'Basic custom'})
    assert response.json['has_authorization']
    response = client.put('/admin/tts-config', headers=admin, json={'enabled':False,'clear_password':True,'clear_authorization':True})
    assert not response.json['has_password'] and not response.json['has_authorization']


@pytest.mark.parametrize('payload', [
    {'speed':0}, {'speed':4.1}, {'speed':True}, {'enabled':1}, {'stream':'true'},
    {'auth_type':'bearer'}, {'password':'x\r\nHeader: secret'},
    {'endpoint':'https://tts.test/v1?key=secret'}, {'username':'name:password'},
    *({field:audio_format} for field in ('response_format','download_format')
      for audio_format in ('aac','opus','flac','wav','pcm')),
    {'volume_multiplier':-1}, {'volume_multiplier':True},
    {'normalization_options':{'normalize':True}}, {'api_key':'unsupported'},
])
def test_invalid_config_is_atomic(app, payload):
    client, admin, _, _, _ = app
    before = tts_service.get_config()
    assert client.put('/admin/tts-config', headers=admin, json=payload).status_code == 400
    assert tts_service.get_config() == before


def test_permissions_generation_dedup_audio_and_revocation(app, monkeypatch):
    client, admin, headers, user, cache = app
    assert client.post('/ai/tts/1').status_code == 401
    assert client.post('/ai/tts/1', headers=headers).status_code == 403
    enable(client, admin, user)
    ai_access.set_permissions(user, {'summary':True})
    models.set_user_settings(user, view_summary=1)
    web_server._save_ai_result(1, summary='重要摘要')
    calls = []
    def generate(config, text, target, **kw):
        calls.append(text)
        target.write_bytes(MP3)
    monkeypatch.setattr(tts_cache, 'synthesize', generate)
    result = client.post('/ai/tts/1', headers=headers, json={'input':'伪造内容','endpoint':'https://evil.test'}).json
    assert result['has_summary']
    assert result['article']['title'] == '原始标题'
    assert ready(cache, result['id'])['status'] == 'ready'
    again = client.post('/ai/tts/1', headers=headers).json
    assert again['id'] == result['id'] and len(calls) == 1
    assert '伪造内容' not in calls[0] and '重要摘要' in calls[0]
    path = '/ai/tts/audio/' + result['id']
    response = client.get(path, headers=headers)
    assert response.status_code == 200 and response.data == MP3
    assert response.headers['Cache-Control'] == 'private, no-store'
    response.close()
    response = client.get(path, headers={**headers, 'Range':'bytes=0-9'})
    assert response.status_code == 206 and response.data == MP3[:10]
    response.close()
    ai_access.set_permissions(user, {'summary':False})
    assert client.get(path, headers=headers).status_code == 403
    assert client.get('/ai/tts/jobs/' + result['id'], headers=headers).status_code == 403
    plain = client.post('/ai/tts/1', headers=headers).json
    assert plain['id'] != result['id'] and not plain['has_summary']
    ready(cache, plain['id'])
    ai_access.set_permissions(user, {'tts':False})
    assert client.get('/ai/tts/audio/' + plain['id'], headers=headers).status_code == 403


def test_service_availability_and_preference(app):
    client, admin, headers, user, _ = app
    ai_access.set_permissions(user, {'tts':True})
    assert client.put('/settings', headers=headers, json={'view_tts':True}).status_code == 409
    client.put('/admin/tts-config', headers=admin, json={
        'enabled':True,'endpoint':'https://tts.example.test/v1','username':'reader','password':'secret'})
    assert client.put('/settings', headers=headers, json={'view_tts':True}).status_code == 200
    assert client.get('/settings', headers=headers).json['access']['view_tts']
    client.put('/settings', headers=headers, json={'view_tts':False})
    assert client.post('/ai/tts/1', headers=headers).status_code == 403


def test_changed_article_and_configuration_expire_old_audio(app):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    result=client.post('/ai/tts/1', headers=headers).json
    ready(cache,result['id'])
    with sqlite3.connect(web_server.NEWS_DB) as db:
        db.execute("UPDATE articles SET body_html='<p>更新后的内容</p>' WHERE id=1")
    assert client.get('/ai/tts/audio/'+result['id'],headers=headers).status_code == 410
    second=client.post('/ai/tts/1',headers=headers).json
    ready(cache,second['id'])
    client.put('/admin/tts-config',headers=admin,json={'speed':1.2})
    assert client.get('/ai/tts/audio/'+second['id'],headers=headers).status_code == 410


def test_tts_article_metadata_uses_the_administrator_source_label(app):
    from source_categories import init_source_categories, update_source_category
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    with sqlite3.connect(web_server.NEWS_DB) as conn:
        conn.row_factory = sqlite3.Row
        init_source_categories(conn)
        update_source_category(conn, '科技观察', 'Tech', '管理员核实来源', status='manual')
    result = client.post('/ai/tts/1', headers=headers).json
    assert result['article']['display_source'] == '管理员核实来源'
    assert result['article']['source_curated'] is True
    assert result['article']['source_labels_read_at'] > 0
    assert ready(cache, result['id'])['status'] == 'ready'


def _translated_article(app, monkeypatch, *, with_translation=True, translation_format='json'):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    with sqlite3.connect(web_server.NEWS_DB) as db:
        db.execute('UPDATE articles SET title=?, original_title=NULL, body_html=? WHERE id=2',
                   (ENGLISH_TITLE, '<h1>'+ENGLISH_TITLE+'</h1><p>'+ENGLISH_BODY+'</p>'))
    ai_access.set_permissions(user, {'translation':True, 'title_shortening':True})
    models.set_user_settings(user, view_translation=1, view_title_translation=1, view_title_shortening=1)
    html = '<h1>'+FULL_CHINESE_TITLE+'</h1><p>'+CHINESE_BODY+'</p>'
    translation = json.dumps({'title':FULL_CHINESE_TITLE,'html':html}) if translation_format=='json' else html
    assert web_server._save_ai_result(2, title_summary='Short English headline',
                                     translation=translation if with_translation else None)
    assert web_server._save_article_title_update(2, FULL_CHINESE_TITLE, 'translation')
    with web_server._news_db_conn() as db:
        db.execute('UPDATE ai_results SET translated_title_summary=? WHERE article_id=2', (SHORT_CHINESE_TITLE,))
        db.commit()
    spoken = []
    def synthesize(config, text, target, **kw):
        spoken.append(text)
        if target is None:
            kw["write_audio"](b"\xff\xfb\x90\xc0" + bytes(413))
        else:
            target.write_bytes(MP3)
    monkeypatch.setattr(tts_cache, 'synthesize', synthesize)
    return spoken, translation


@pytest.mark.parametrize('title_translation,shortening,body_translation,title', [
    (True,True,True,SHORT_CHINESE_TITLE), (True,False,True,FULL_CHINESE_TITLE),
    (False,True,True,'Short English headline'), (False,False,True,ENGLISH_TITLE),
    (True,True,False,SHORT_CHINESE_TITLE), (False,True,False,'Short English headline'),
    (False,False,False,ENGLISH_TITLE),
])
def test_tts_matches_display_title_and_uses_available_translation(app, monkeypatch, title_translation, shortening, body_translation, title):
    client, _, headers, user, cache = app
    spoken, _ = _translated_article(app, monkeypatch)
    models.set_user_settings(user, view_title_translation=title_translation,
                             view_title_shortening=shortening, view_translation=body_translation)
    response = client.post('/ai/tts/2', headers=headers)
    assert response.status_code in {200,202}
    data = response.json
    assert ready(cache, data['id'])['status'] == 'ready'
    assert data['article']['title'] == title
    narration = "".join(spoken)
    request_count = len(spoken)
    assert narration.startswith(title)
    assert data['has_translation'] is body_translation
    assert (CHINESE_SPOKEN if body_translation else ENGLISH_BODY) in narration
    assert (ENGLISH_BODY if body_translation else CHINESE_SPOKEN) not in narration
    if shortening:
        assert ENGLISH_TITLE not in narration
    if title_translation and shortening and body_translation:
        assert FULL_CHINESE_TITLE not in narration
        assert narration.count(SHORT_CHINESE_TITLE) == 1
    # Client-supplied content cannot replace the authorized server result.
    again = client.post('/ai/tts/2', headers=headers, json={'title':'伪造标题','translation':'伪造译文'})
    assert again.json['id'] == data['id'] and len(spoken) == request_count


@pytest.mark.parametrize('translation_format',['json','html'])
def test_translation_completion_and_updates_expire_original_audio(app, monkeypatch, translation_format):
    client, _, headers, _, cache = app
    spoken, translation = _translated_article(app, monkeypatch, with_translation=False, translation_format=translation_format)
    first = client.post('/ai/tts/2', headers=headers).json
    ready(cache, first['id'])
    assert first['has_translation'] is False and ENGLISH_BODY in spoken[0]
    assert web_server._save_ai_result(2, translation=translation)
    for path in ('/ai/tts/jobs/','/ai/tts/audio/','/ai/tts/stream/'):
        assert client.get(path+first['id'], headers=headers).status_code == 410
    second = client.post('/ai/tts/2', headers=headers).json
    ready(cache, second['id'])
    assert first['id'] != second['id'] and second['has_translation']
    assert CHINESE_SPOKEN in spoken[-1] and ENGLISH_BODY not in spoken[-1]
    assert web_server._save_ai_result(2, translation='<p>更新完成的另一版中文正文。</p>')
    assert client.get('/ai/tts/audio/'+second['id'], headers=headers).status_code == 410


@pytest.mark.parametrize('preference',['view_translation','view_title_translation','view_title_shortening'])
def test_tts_rechecks_permissions_of_selected_title_and_body(app, monkeypatch, preference):
    client, _, headers, user, cache = app
    _translated_article(app, monkeypatch)
    result = client.post('/ai/tts/2', headers=headers).json
    ready(cache, result['id'])
    assert preference in result['required_preferences']
    models.set_user_settings(user, **{preference:False})
    for path in ('/ai/tts/jobs/','/ai/tts/audio/','/ai/tts/stream/'):
        assert client.get(path+result['id'], headers=headers).status_code == 403
    replacement = client.post('/ai/tts/2', headers=headers).json
    ready(cache, replacement['id'])
    assert replacement['id'] != result['id']
    assert preference not in replacement['required_preferences']
    ai_access.set_permissions(user, {'translation':False})
    original = client.post('/ai/tts/2', headers=headers).json
    ready(cache, original['id'])
    assert not original['has_translation']
    assert original['article']['title'] in {ENGLISH_TITLE,'Short English headline'}


def test_identical_original_and_translated_text_have_separate_audio_grants(app):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    ai_access.set_permissions(user, {'translation':True})
    models.set_user_settings(user, view_translation=1)
    admin_id = models.get_user_by_email('admin@tts.test')['id']
    models.set_user_settings(admin_id, view_tts=1)
    with sqlite3.connect(web_server.NEWS_DB) as db:
        db.execute("UPDATE articles SET title='同一标题',body_html='<p>同一正文。</p>' WHERE id=2")
    assert web_server._save_ai_result(2, translation='<p>同一正文。</p>')
    translated = client.post('/ai/tts/2', headers=headers).json
    ready(cache, translated['id'])
    original = client.post('/ai/tts/2', headers=admin).json
    ready(cache, original['id'])
    assert translated['has_translation'] and not original['has_translation']
    assert translated['id'] != original['id']
    assert cache.get(translated['id'])['text_hash'] == cache.get(original['id'])['text_hash']
    ai_access.set_permissions(user, {'translation':False})
    assert client.get('/ai/tts/audio/'+translated['id'], headers=headers).status_code == 403
    response = client.get('/ai/tts/audio/'+original['id'], headers=admin)
    assert response.data == MP3
    response.close()


def test_short_title_does_not_repeat_embedded_full_article_headlines():
    text, _ = listening_text(SHORT_CHINESE_TITLE,
        '<h1>'+ENGLISH_TITLE+'</h1><h1>'+FULL_CHINESE_TITLE+'</h1><p>'+CHINESE_BODY+'</p>',
        title_aliases=[ENGLISH_TITLE,FULL_CHINESE_TITLE])
    assert text.startswith(SHORT_CHINESE_TITLE)
    assert ENGLISH_TITLE not in text and FULL_CHINESE_TITLE not in text
    assert CHINESE_BODY in text


def test_inflight_deletion_never_republishes_audio(app, monkeypatch):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    started, finish = threading.Event(), threading.Event()
    def generate(config,text,target,**kw):
        started.set()
        assert finish.wait(3)
        target.write_bytes(MP3)
    monkeypatch.setattr(tts_cache,'synthesize',generate)
    result=client.post('/ai/tts/1',headers=headers).json
    assert started.wait(2)
    cache.invalidate_articles([1])
    finish.set()
    cache.pool.shutdown(wait=True)
    assert not list(cache.directory.glob('*.mp3')) and not list(cache.directory.glob('*.part'))
    assert client.get('/ai/tts/audio/'+result['id'],headers=headers).status_code == 410


def test_ttl_cleanup_protects_active_transfers_and_startup_removes_orphans(app):
    client, admin, headers, user, cache=app
    enable(client,admin,user)
    result=client.post('/ai/tts/1',headers=headers).json
    ready(cache,result['id'])
    path=cache.acquire(result['id'])
    cache.jobs[result['id']]['created_at']-=3601
    cache.cleanup()
    assert path.exists()
    cache.release(result['id'])
    assert not path.exists()
    orphans=[cache.directory/('a'*32+'.'+suffix) for suffix in ('part','mp3','opus','flac','wav')]
    for orphan in orphans:
        orphan.write_bytes(b'orphaned')
    other_file=cache.directory/'notes.flac';other_file.write_bytes(b'keep')
    fresh=tts_cache.TTSCache(cache.directory)
    fresh._clean_loop=lambda:None
    fresh.start()
    assert all(not orphan.exists() for orphan in orphans)
    assert other_file.read_bytes()==b'keep'
    fresh.pool.shutdown()


def test_capacity_reserves_downloads_and_never_evicts_a_leased_file(tmp_path,monkeypatch):
    cache=tts_cache.TTSCache(tmp_path/'bounded',max_bytes=100)
    monkeypatch.setattr(cache,'_clean_loop',lambda:None)
    monkeypatch.setattr(tts_cache,'synthesize',lambda config,text,target,**kw:target.write_bytes(MP3))
    config={**tts_service.DEFAULT_CONFIG,'enabled':True,'password':'secret'}
    first=cache.request(1,1,config,'first',False)
    assert ready(cache,first['id'])['status']=='ready'
    path=cache.acquire(first['id'])
    second=cache.request(2,2,config,'second',False)
    assert ready(cache,second['id'])['code']=='TTS_STORAGE_FULL'
    assert path.exists() and cache.reserved_bytes==0
    cache.release(first['id'])
    third=cache.request(3,3,config,'third',False)
    assert ready(cache,third['id'])['status']=='ready'
    assert not path.exists() and sum(p.stat().st_size for p in cache.directory.iterdir())<=100
    cache.pool.shutdown()


def test_queued_deleted_article_does_not_call_provider(tmp_path,monkeypatch):
    cache=tts_cache.TTSCache(tmp_path/'queued',workers=1)
    monkeypatch.setattr(cache,'_clean_loop',lambda:None)
    started,finish=threading.Event(),threading.Event()
    calls=[]
    def generate(config,text,target,**kw):
        calls.append(text);started.set()
        assert finish.wait(3)
        target.write_bytes(MP3)
    monkeypatch.setattr(tts_cache,'synthesize',generate)
    config={**tts_service.DEFAULT_CONFIG,'enabled':True,'password':'secret'}
    cache.request(1,1,config,'first',False)
    assert started.wait(2)
    queued=cache.request(2,2,config,'deleted',False)
    cache.invalidate_articles([2])
    finish.set()
    cache.pool.shutdown(wait=True)
    assert calls==['first'] and cache.reserved_bytes==0
    assert not (cache.directory/(queued['id']+'.mp3')).exists()


class ProviderResponse:
    status_code=200
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def iter_content(self,size):yield MP3


def test_kokoro_request_contract_and_custom_auth(tmp_path, monkeypatch):
    calls=[]
    def post(url,**kwargs):calls.append((url,kwargs));return ProviderResponse()
    monkeypatch.setattr(tts_service,'safe_post',post)
    config={**tts_service.DEFAULT_CONFIG,'enabled':True,'endpoint':'https://tts.example.test/v1',
            'username':'reader','password':'密码'}
    target=tmp_path/'audio.mp3'
    tts_service.synthesize(config,'标题。正文。',target)
    url,kw=calls[0]
    assert url=='https://tts.example.test/v1/audio/speech'
    assert kw['json']=={'model':'kokoro','input':'标题。正文。','voice':'zf_001(0.30)+zf_022(0.45)+zf_026(0.25)',
                        'speed':1.23,'lang_code':'z','response_format':'mp3','stream':True,
                        'return_download_link':False}
    assert kw['headers']['Authorization']=='Basic '+base64.b64encode('reader:密码'.encode()).decode()
    assert kw['stream'] is True and kw['max_redirects']==0 and target.read_bytes()==MP3
    config.update(auth_type='authorization',authorization='Basic custom-header')
    tts_service.synthesize(config,'正文。',target)
    assert calls[-1][1]['headers']['Authorization']=='Basic custom-header'
    config['stream'] = False
    tts_service.synthesize(config,'关闭流式。',target)
    assert calls[-1][1]['json']['stream'] is False


def test_provider_publishes_flushed_bytes_before_completion(tmp_path, monkeypatch):
    target = tmp_path/'progress.mp3'
    published = []
    class StreamingResponse(ProviderResponse):
        def iter_content(self, size):
            assert size <= 4096
            yield MP3[:2]
            assert published == []
            yield MP3[2:]
            assert published == [len(MP3)]
            assert target.read_bytes() == MP3
            yield b'next audio bytes'
    monkeypatch.setattr(tts_service, 'safe_post', lambda *args, **kw: StreamingResponse())
    config = {**tts_service.DEFAULT_CONFIG, 'enabled':True,
              'endpoint':'https://tts.example.test/v1', 'username':'reader', 'password':'secret'}
    tts_service.synthesize(config, '正文。', target, on_progress=published.append)
    assert published == [len(MP3), len(target.read_bytes())]


@pytest.mark.parametrize('outcome', ['complete', 'failure', 'deleted', 'disconnect'])
def test_live_audio_arrives_before_generation_finishes(app, monkeypatch, outcome):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    published, finish = threading.Event(), threading.Event()
    tail = b'remaining MP3 frames'
    def generate(config, text, target, on_progress, **kw):
        with target.open('wb') as output:
            output.write(MP3); output.flush(); on_progress(len(MP3)); published.set()
            assert finish.wait(5)
            if outcome == 'failure':
                raise TTSError('TTS_TIMEOUT', '语音生成超时，请重试', 504)
            output.write(tail)
    monkeypatch.setattr(tts_cache, 'synthesize', generate)
    response = None
    try:
        result = client.post('/ai/tts/1', headers=headers).json
        assert result['stream_url'] == '/ai/tts/stream/' + result['id']
        assert published.wait(2)
        assert client.get(result['stream_url']).status_code == 401
        response = client.get(result['stream_url'], headers=headers, buffered=False)
        assert response.status_code == 200
        assert response.headers['X-Accel-Buffering'] == 'no'
        assert response.headers['Cache-Control'] == 'private, no-store'
        chunks = iter(response.response)
        assert next(chunks) == MP3
        assert cache.get(result['id'])['status'] == 'generating'
        assert cache.jobs[result['id']]['leases'] == 1
        if outcome == 'disconnect':
            response.close()
            assert cache.jobs[result['id']]['leases'] == 0
        if outcome == 'deleted':
            cache.invalidate_articles([1])
        finish.set()
        cache.pool.shutdown(wait=True)
        if outcome == 'complete':
            assert b''.join(chunks) == tail
            assert cache.get(result['id'])['status'] == 'ready'
            assert (cache.directory/(result['id']+'.mp3')).read_bytes() == MP3 + tail
        elif outcome in {'failure', 'deleted'}:
            with pytest.raises(TTSError) as error:
                next(chunks)
            assert error.value.code == ('TTS_TIMEOUT' if outcome == 'failure' else 'TTS_EXPIRED')
        response.close()
        if outcome == 'deleted':
            assert result['id'] not in cache.jobs
        else:
            assert cache.jobs[result['id']]['leases'] == 0
        assert cache.reserved_bytes == 0
    finally:
        finish.set()
        if response:
            response.close()


def test_stream_checks_permissions_expiry_and_early_provider_failure(app, monkeypatch):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    result = client.post('/ai/tts/1', headers=headers).json
    ready(cache, result['id'])
    response = client.get(result['stream_url'], headers=headers)
    assert response.data == MP3
    response.close()
    ai_access.set_permissions(user, {'tts':False})
    assert client.get(result['stream_url'], headers=headers).status_code == 403
    ai_access.set_permissions(user, {'tts':True})
    models.set_user_settings(user, view_tts=1)
    client.put('/admin/tts-config', headers=admin, json={'speed':1.1})
    assert client.get(result['stream_url'], headers=headers).status_code == 410
    def fail(*args, **kw):
        raise TTSError('TTS_UPSTREAM_ERROR', '语音服务暂时不可用', 502, '上游返回 HTTP 401')
    monkeypatch.setattr(tts_cache, 'synthesize', fail)
    failed = client.post('/ai/tts/1', headers=headers).json
    ready(cache, failed['id'])
    path = '/ai/tts/stream/' + failed['id']
    response = client.get(path, headers=headers)
    assert response.status_code == 502 and response.json['code'] == 'TTS_UPSTREAM_ERROR'
    assert 'detail' not in response.json
    admin_id = models.get_db().execute("SELECT id FROM users WHERE role='admin'").fetchone()[0]
    models.set_user_settings(admin_id, view_tts=1)
    assert client.get(path, headers=admin).json['detail'] == '上游返回 HTTP 401'
    assert cache.jobs[failed['id']]['leases'] == 0


def test_admin_can_configure_optional_kokoro_parameters(app, tmp_path, monkeypatch):
    client, admin, _, _, _ = app
    options = {**tts_service.NORMALIZATION_DEFAULTS, 'unit_normalization':True,
               'url_normalization':False}
    response = client.put('/admin/tts-config', headers=admin, json={
        'enabled':True, 'endpoint':'https://tts.example.test/v1', 'username':'reader',
        'password':'secret', 'model':'tts-1-hd', 'voice':'zf_001(0.5)+zf_022(0.5)',
        'lang_code':None, 'speed':3.5, 'response_format':'mp3', 'stream':True,
        'volume_multiplier':0.8, 'return_download_link':True,
        'download_format':'mp3', 'normalization_options':options,
    })
    assert response.status_code == 200
    assert response.json['normalization_options'] == options
    assert response.json['lang_code'] is None
    calls = []
    def post(url, **kwargs):
        calls.append(kwargs)
        return ProviderResponse()
    monkeypatch.setattr(tts_service, 'safe_post', post)
    target = tmp_path/'speech.mp3'
    tts_service.synthesize(tts_service.get_config(), '测试文本', target)
    payload = calls[0]['json']
    assert payload == {
        'model':'tts-1-hd', 'input':'测试文本', 'voice':'zf_001(0.5)+zf_022(0.5)',
        'speed':3.5, 'response_format':'mp3', 'stream':True,
        'return_download_link':True, 'volume_multiplier':0.8,
        'download_format':'mp3', 'normalization_options':options,
    }
    assert calls[0]['headers']['Accept'] == 'audio/mpeg'
    assert target.read_bytes() == MP3


@pytest.mark.parametrize('legacy_format', ['opus','flac','wav','pcm'])
def test_legacy_audio_formats_fall_back_to_mp3(app, monkeypatch, legacy_format, preview_mp3):
    monkeypatch.setitem(globals(), "MP3", preview_mp3)
    client, admin, user_headers, user, cache = app
    enable(client, admin, user)
    legacy_config = {**tts_service.get_config(), 'response_format':legacy_format,
                     'download_format':legacy_format, 'return_download_link':True}
    models.set_app_state(tts_service.CONFIG_KEY, json.dumps(legacy_config))
    config = client.get('/admin/tts-config', headers=admin).json
    assert config['response_format'] == config['download_format'] == 'mp3'
    assert client.put('/admin/tts-config', headers=admin, json={'speed':1.2}).status_code == 200
    calls = []
    def post(url, **kwargs):
        calls.append(kwargs)
        return ProviderResponse()
    monkeypatch.setattr(tts_service, 'safe_post', post)
    monkeypatch.setattr(tts_cache, 'synthesize', tts_service.synthesize)
    test_audio = client.post('/admin/tts-test', headers=admin)
    assert test_audio.status_code == 200 and test_audio.mimetype == 'audio/mpeg'
    assert test_audio.data == MP3
    result = client.post('/ai/tts/1', headers=user_headers).json
    assert ready(cache, result['id'])['status'] == 'ready'
    assert len(calls) == 2
    for call in calls:
        assert call['json']['response_format'] == call['json']['download_format'] == 'mp3'
        assert call['headers']['Accept'] == 'audio/mpeg'
    assert (cache.directory / (result['id'] + '.mp3')).exists()
    audio = client.get('/ai/tts/audio/' + result['id'], headers=user_headers)
    assert audio.status_code == 200 and audio.mimetype == 'audio/mpeg'
    assert audio.headers['Content-Disposition'].endswith('news.mp3')
    assert audio.data == MP3
    audio.close()


@pytest.mark.parametrize('kind', ['timeout','auth','html'])
def test_provider_failures_are_safe_and_actionable(tmp_path,monkeypatch,kind):
    def post(*args,**kwargs):
        if kind=='timeout':raise requests.ReadTimeout('password=do-not-leak')
        response=ProviderResponse()
        if kind=='auth':response.status_code=401
        if kind=='html':response.iter_content=lambda size:iter([b'<html>password=do-not-leak</html>'])
        return response
    monkeypatch.setattr(tts_service,'safe_post',post)
    with pytest.raises(TTSError) as error:
        tts_service.synthesize({**tts_service.DEFAULT_CONFIG,'enabled':True,
                                'endpoint':'https://tts.example.test/v1','username':'reader',
                                'password':'secret'},'正文',tmp_path/'a.mp3')
    assert error.value.code=={'timeout':'TTS_TIMEOUT','auth':'TTS_UPSTREAM_ERROR','html':'TTS_INVALID_AUDIO'}[kind]
    assert 'do-not-leak' not in str(error.value)


@pytest.mark.parametrize("rejected", [False, True])
def test_mixed_article_switches_voice_without_ai_and_falls_back_once(app, monkeypatch, rejected):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    sentence = "The research team will open its doors to the public next month."
    body = f"<p>同比增长2.8%。</p><p>{sentence}</p><p>测试。</p><p>{sentence}</p><p>结束。</p>"
    with sqlite3.connect(web_server.NEWS_DB) as db:
        db.execute("UPDATE articles SET body_html=? WHERE id=1", (body,))
    attempts, completed = [], []

    def render(config, text, target, **kwargs):
        attempts.append(config["lang_code"])
        if config["lang_code"] == "a":
            assert config["voice"] == "af_maple" and config["speed"] == 1.23
            if rejected:
                raise TTSError("TTS_UPSTREAM_ERROR", "unsupported voice", upstream_status=422)
        completed.append(text)
        kwargs["write_audio"](b"\xff\xfb\x90\xc0" + bytes(413))

    monkeypatch.setattr(tts_cache, "synthesize", render)
    result = client.post("/ai/tts/1", headers=headers).json
    assert ready(cache, result["id"])["status"] == "ready"
    assert cache.get(result["id"])["unprepared_segments"] == []
    assert attempts == (list("zazzzz") if rejected else list("zazaz"))
    assert "".join(completed) == listening_text("原始标题", body)[0].replace("2.8%", "百分之二点八")
    assert client.post("/ai/tts/1", headers=headers).json["id"] == result["id"]


def test_model_catalogs_are_admin_only_and_keep_credentials_scoped(app, monkeypatch):
    client, admin, reader, _, _ = app
    base = "https://gateway.example.test/v1"
    models.set_system_ai_config(endpoint=base, api_key="chat-secret")
    tts_service.save_config(dict(endpoint=base, username="reader", password="reader-secret"))
    tts_service.save_podcast_config(dict(endpoint=base, auth_type="authorization", authorization="Bearer show-secret"))
    calls = []

    def get(url, **options):
        assert url == base + "/models" and options["max_redirects"] == 0
        calls.append(options["headers"])
        result = requests.Response()
        result.status_code = 200
        result._content = b'{"data":[{"id":"voice-custom"},{"id":"chat-pro"},{"id":"voice-custom"}]}'
        result._content_consumed = True
        return result

    monkeypatch.setattr("model_catalog.safe_get", get)
    for path, auth, expected in (
        ("system-ai-config", {"provider_type": "openai"}, {"Authorization": "Bearer chat-secret"}),
        ("system-ai-config", {"provider_type": "claude", "api_key": "fresh-key"},
         {"x-api-key": "fresh-key", "anthropic-version": "2023-06-01"}),
        ("tts-config", {"auth_type": "basic", "username": "reader"},
         {"Authorization": "Basic " + base64.b64encode(b"reader:reader-secret").decode()}),
        ("podcast/tts-config", {"auth_type": "authorization"}, {"Authorization": "Bearer show-secret"}),
    ):
        url = "/admin/" + path + "/models"
        data = {"endpoint": base, **auth}
        before = len(calls)
        assert client.post(url, headers=reader, json=data).status_code == 403
        changed = {**data, "endpoint": "https://elsewhere.example.test/v1", "api_key": ""}
        assert client.post(url, headers=admin, json=changed).status_code == 400
        assert client.post(url, headers=admin, json=[]).status_code == 400
        assert len(calls) == before
        response = client.post(url, headers=admin, json=data)
        assert response.json == {"models": ["chat-pro", "voice-custom"]}
        assert "no-store" in response.headers["Cache-Control"]
        assert calls[-1] == expected
    assert models.get_system_ai_config()["api_key"] == "chat-secret"
    for path in ("/admin/tts-config", "/admin/podcast/tts-config"):
        assert client.put(path, headers=admin, json={"model": "voice-custom"}).json["model"] == "voice-custom"
        assert client.get(path, headers=admin).json["model"] == "voice-custom"


def test_catalog_failure_does_not_echo_provider_response(app, monkeypatch):
    client, admin, *_ = app
    def fail(*args, **kwargs):
        raise requests.ConnectionError("secret in provider response")
    monkeypatch.setattr("model_catalog.safe_get", fail)
    result = client.post("/admin/system-ai-config/models", headers=admin,
                         json={"endpoint": "https://gateway.example.test", "api_key": "test-key"})
    assert "手动填写" in result.json["error"] and "secret" not in result.json["error"]


@pytest.mark.parametrize("url, config_key", [
    ("/admin/tts-test", tts_service.CONFIG_KEY),
    ("/admin/podcast/test", tts_service.PODCAST_CONFIG_KEY),
])
def test_preview_uses_draft_without_persisting_secrets(app, monkeypatch, preview_mp3, url, config_key):
    client, admin, reader, *_ = app
    base = "https://voice.example.test/v1"
    before = tts_service.save_config(dict(endpoint=base, auth_type="authorization", authorization="Bearer old"),
                                     config_key=config_key)
    calls = []

    def post(endpoint, **kwargs):
        calls.append((endpoint, kwargs))
        result = ProviderResponse()
        result.iter_content = lambda size: [preview_mp3]
        return result

    monkeypatch.setattr(tts_service, "safe_post", post)
    draft = dict(model="gateway/custom", speed=1.5, voice="new", authorization="")
    assert client.post(url, json=draft, headers=reader).status_code == 403
    assert client.post(url, json={**draft, "speed": 5}, headers=admin).status_code == 400
    assert client.post(url, json={**draft, "clear_authorization": True}, headers=admin).status_code == 400
    other = "https://other.example.test/v1"
    assert client.post(url, json={**draft, "endpoint": other}, headers=admin).status_code == 400
    assert not calls
    result = client.post(url, json=draft, headers=admin)
    assert result.data == preview_mp3 and "no-store" in result.headers["Cache-Control"]
    endpoint, req = calls.pop()
    assert endpoint == base + "/audio/speech"
    assert req["json"]["model"] == draft["model"] and req["json"]["speed"] == 1.5
    assert req["json"]["voice"] == "new" and req["headers"]["Authorization"] == "Bearer old"
    draft.update(endpoint=other, authorization="Bearer temp")
    assert client.post(url, json=draft, headers=admin).status_code == 200
    endpoint, req = calls.pop()
    assert endpoint == other + "/audio/speech" and req["headers"]["Authorization"] == "Bearer temp"
    monkeypatch.setattr(tts_service, "safe_post", lambda *args, **kwargs: ProviderResponse())
    assert client.post(url, json=draft, headers=admin).json["code"] == "TTS_INVALID_AUDIO"
    monkeypatch.setattr(ProviderResponse, "status_code", 422)
    error = client.post(url, json=draft, headers=admin)
    assert error.status_code == 502 and error.json["code"] == "TTS_INCOMPATIBLE"
    assert "Bearer" not in error.get_data(as_text=True)
    assert before == tts_service.get_config(config_key=config_key)


def test_article_starts_before_annotation_and_dictionary_load(app, monkeypatch):
    client, admin, headers, user, cache = app
    enable(client, admin, user)
    models.set_system_ai_config(enabled=True, api_key="mock-key", model="mock-model")
    with sqlite3.connect(web_server.NEWS_DB) as db:
        db.execute("UPDATE articles SET body_html=? WHERE id=1", ("<p>请拨打110报警。现场有2名记者。</p>",))
    from concurrent.futures import Future
    pending = Future()
    monkeypatch.setattr(tts_preparation.speech_preparation, "submit", lambda *_: pending)
    monkeypatch.setattr(tts_cache, "lexicon_ready", lambda: False)
    events = []
    monkeypatch.setattr(tts_cache, "warm_lexicon", lambda: events.append("warm"))
    def render(config, text, target, **kwargs):
        events.append(text)
        target.write_bytes(MP3)
        kwargs["on_progress"](len(MP3))
    monkeypatch.setattr(tts_cache, "synthesize", render)
    try:
        job = client.post("/ai/tts/1", headers=headers).json["id"]
        assert ready(cache, job)["status"] == "ready"
        assert not pending.done()
        assert "请拨打幺幺零报警。现场有两名记者。" in events[0]
        assert events[1:] == ["warm"]
    finally:
        pending.set_result(None)
