"""Loopback-only simulator fixture, with fresh data and no external notifications."""
from argparse import ArgumentParser
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import secrets
import sys
import time
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]


def main():
    args = ArgumentParser()
    args.add_argument("--cert", type=Path, required=True)
    args.add_argument("--key", type=Path, required=True)
    args.add_argument("--port", type=int, default=18443)
    args.add_argument("--label", default="A")
    settings = args.parse_args()
    with TemporaryDirectory(prefix="RayNewsQA-") as directory:
        # Run in a separate process. Never point this app at a development or user database.
        os.environ.update(
            DATA_DIR=directory, RAYNEWS_SECRET=secrets.token_hex(32),
            TTS_TEMP_DIR=str(Path(directory) / "qa-speech"),
            RAYNEWS_PUBLIC_URL=f"https://localhost:{settings.port}",
            RESEND_API_KEY="fixture", RAYNEWS_FROM_EMAIL="qa@example.test",
        )
        sys.path.insert(0, str(ROOT))
        from flask import Response, request, send_file
        import ai_access
        import fetcher
        import ios_bindings
        import models
        import notifier
        from podcast_feed import rss_feed
        import refresh_server
        import tts_cache
        import tts_service
        import web_server
        from werkzeug.serving import make_server

        notifier.send_email = Mock(return_value={"id": "test-email"})
        web_server._pin_favorite_article_images = Mock()
        web_server.unpin_article_images = Mock()
        site = web_server.app
        connection = fetcher.init_db()
        now = datetime.now()
        for i in range(1, 76):
            dt = now - timedelta(minutes=(75 - i) * 30)
            paragraphs = "".join(
                f"<p>第 {n} 段。模拟器离线阅读测试。关闭网络后仍可从上次位置继续阅读公开文章。</p>"
                for n in range(1, 41)
            )
            html = (
                f"<h2>站点 {settings.label} 原文 {i}</h2><p>只在正文里的关键词 山茶花。</p>"
                "<blockquote>原文引用</blockquote><ol><li>第一项</li><li>第二项</li></ol>"
                '<a href="https://example.test/reference">参考链接</a>'
                '<table><tr><th>城市</th><th>天气</th></tr><tr><td>杭州</td><td>晴</td></tr></table>'
                '<img src="https://example.test/image.png" alt="测试配图">'
                '<script>unwanted()</script>' + paragraphs
            )
            if i == 72:
                html = html.replace("image.png", "interrupted.png")
            connection.execute(
                """INSERT INTO articles
                   (id,title,source,feed_source,group_source,date,time,timestamp,thumb,body_html,has_full_content,telegraph_url)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (i, f"站点 {settings.label} · 测试新闻 {i}", "RayNews", "RayNews", "RayNews",
                 dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M"), int(dt.timestamp()),
                 "https://example.test/image.png" if i % 2 else "", html, int(i % 4 != 0),
                 f"https://example.test/article/{i}"),
            )
        connection.commit()
        connection.close()
        # The real job queue, stream, listener cancellation and auth endpoints
        # all run locally. Replace only the provider with valid silent MP3 frames.
        models.set_app_state(tts_service.CONFIG_KEY, json.dumps({
            "enabled": True, "endpoint": "https://example.test/", "model": "fixture",
            "lang_code": "a", "username": "fixture", "password": "unused",
        }))

        frame = bytes.fromhex("fffb90c0") + bytes(413)  # MPEG-1 Layer III, 44.1 kHz, mono

        sample = os.environ.get("RAYNEWS_TEST_SPEECH_MP3")
        speech = Path(sample).read_bytes() if sample else frame * 504

        def synthesize_fixture(config, text, target, *, on_progress, **kwargs):
            with target.open("wb") as output:
                for part in range(12):
                    output.write(speech[part * len(speech) // 12:(part + 1) * len(speech) // 12])
                    output.flush()
                    on_progress(output.tell())
                    time.sleep(0.25)

        tts_cache.synthesize = synthesize_fixture

        for user, role in (("reader", "user"), ("narrator", "user"), ("manager", "admin"),
                           ("offline", "user")):
            account = models.create_user(user + "@example.test", "local-test-password", user, role)
            if role == "user":
                ai_access.set_permissions(account["id"], {s: True for s in ai_access.SERVICES})
            if user == "narrator":
                folder = Path(web_server.AVATARS_DIR)
                folder.mkdir(exist_ok=True)
                filename = f"{account['id']}.png"
                (folder / filename).write_bytes((ROOT / "frontend/android-chrome-192x192.png").read_bytes())
                models.update_user(account["id"], avatar_url=f"/avatars/{filename}?v=1")
            models.set_user_settings(account["id"], view_daily_digest=1, view_summary=1, view_translation=1,
                                     view_tts=int(user == "narrator"))
        web_server._init_ai_results_table()
        web_server._save_ai_result(75, summary="仅授权用户能看到的摘要。", translation=json.dumps(
            {"html": "<p>仅授权用户能看到的译文。</p>"}, ensure_ascii=False))
        day = web_server._daily_summary_run_date(web_server._daily_summary_now(), web_server.get_daily_summary_config())
        web_server._save_daily_summary_global_cache(day, (
            "## 今日要闻\n1. **社区图书馆开放：** 老车站改建的图书馆开放至晚上十点。　来源：[城市日报](/#/article/27-01-02-74)\n"
            "2. **周末出行**，新增河岸接驳车，末班车将在闭馆后十五分钟发车。\n"
            "## 科技\n- **天文观测：** 高原天文台首次公开深空观测影像。"
        ), 75, {})
        image = (ROOT / "frontend/android-chrome-192x192.png").read_bytes()

        # Render the same RSS as the production website, with local media that supports byte ranges.
        episode = Path(directory) / "episode.mp3"
        episode.write_bytes(frame * 750)
        podcast = rss_feed(
            {"title": "本机播客", "description": "播客测试", "author": "QA", "cover_url": "",
             "use_admin_email": False, "owner_email": ""},
            [{"guid": str(i), "digest_date": f"2026-11-0{i}", "published": {
                "title": f"第 {i} 期 · 科技 & 阅读", "published_at": 1793552400 - (2 - i) * 86400,
                "description": "测试节目", "revision": 1,
                "audio": {"duration": 20, "size": episode.stat().st_size},
            }} for i in (2, 1)],
            os.environ["RAYNEWS_PUBLIC_URL"],
        )

        busy_listeners = set()

        @site.before_request
        def public_requests_are_anonymous():
            if request.method == "POST" and request.path == "/ai/tts/72":
                return {"code": "TTS_DISABLED", "error": "请先开启语音阅读"}, 403
            if request.method == "POST" and request.path == "/ai/tts/73":
                listener = request.headers.get("X-TTS-Listener")
                if listener not in busy_listeners:
                    busy_listeners.add(listener)
                    return {"code": "TTS_BUSY", "error": "已有语音正在生成，请稍后再试"}, 429
            if request.path in ("/auth/ios/bind", "/auth/ios/capabilities", "/sources/public",
                                "/img-cache") or request.path.startswith(("/api/", "/podcast/", "/avatars/")):
                if "Authorization" in request.headers or "Cookie" in request.headers:
                    raise AssertionError("Credentials received on a public request")
            if request.path == "/podcast/feed.xml":
                return Response(podcast, mimetype="application/rss+xml")
            if request.path.startswith("/podcast/audio/"):
                return send_file(episode, mimetype="audio/mpeg", conditional=True)
            if settings.label == "B" and request.path.startswith("/ai/tts/stream/"):
                return Response(status=503)  # older reverse proxy without streaming
            if request.path == "/admin/articles/purge" and (request.get_json(silent=True) or {}).get("dry_run") is not True:
                return Response(status=403)
            if request.path in ("/auth/refresh", "/settings/test-notification", "/admin/notifications/broadcast"):
                return Response(status=403)

        @site.get("/api/news")
        def news():
            return Response(refresh_server.api_news_list(request.args.to_dict(flat=False)), mimetype="application/json")

        @site.get("/legacy/api/news")
        def legacy_news():
            args = request.args.to_dict(flat=False)
            args.pop("after", None)
            args.pop("cursor", None)
            return Response(refresh_server.api_news_list(args), mimetype="application/json")

        @site.get("/api/news/title-updates")
        def title_updates():
            return Response(refresh_server.api_title_updates(request.args.to_dict(flat=False)), mimetype="application/json")

        @site.get("/api/news/<int:article_id>")
        def detail(article_id):
            return Response(refresh_server.api_news_detail(article_id), mimetype="application/json")

        interrupt_image_once = True

        @site.get("/img-cache")
        def thumbnail():
            nonlocal interrupt_image_once
            if interrupt_image_once and "interrupted.png" in request.args.get("url", ""):
                interrupt_image_once = False
                return Response(status=503)
            return Response(image, mimetype="image/png")

        @site.get("/avatars/<path:name>")
        def avatar(name):
            from flask import send_from_directory
            return send_from_directory(web_server.AVATARS_DIR, name)

        @site.get("/legacy/auth/ios/capabilities")
        def no_binding():
            return Response(status=404)

        @site.get("/redirect/auth/ios/capabilities")
        def redirect():
            return Response(status=307, headers={"Location": "/auth/ios/capabilities"})

        Thread(target=ios_bindings.delivery_loop, daemon=True).start()
        with make_server("127.0.0.1", settings.port, site, threaded=True,
                         ssl_context=(str(settings.cert), str(settings.key))) as server:
            print(f"Listening at https://localhost:{settings.port}", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
