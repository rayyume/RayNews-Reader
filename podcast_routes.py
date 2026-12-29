"""Admin previews and public RSS/media access for the morning show."""

from datetime import date
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from flask import Response, jsonify, redirect, request, send_file, url_for

from model_catalog import tts_models
from auth import require_role
from podcast_audio import AUDIO_MIME, AudioError, PodcastAudio, storage_probe_audio
from podcast_feed import rss_feed, rss_owner_email, show_notes
from podcast_jobs import PodcastError, generate_at
from podcast_script import INTRO_TRANSITION
from podcast_storage import PodcastStorageError, r2_configured, r2_credentials_configured, r2_feed_url, test_bucket
from podcast_tuning import probe_recognition
from public_urls import public_site_origin
from tts_service import (PODCAST_CONFIG_KEY, TTSError, configured, get_podcast_config, preview_speech,
                         public_config, save_podcast_config)


def register_podcast_routes(app, jobs):
    def valid_day(value):
        try:
            return date.fromisoformat(value).isoformat() == value
        except (TypeError, ValueError):
            return False

    def response(data, status=200):
        result = jsonify(data)
        result.headers["Cache-Control"] = "no-store"
        return result, status

    def can_preview(episode):
        return bool(episode and episode["state"] in {"ready", "needs_review", "published", "failed", "ai_paused"}
                    and episode["draft"].get("media"))

    def today_status(episode):
        if not episode:
            return None
        status = {**{k: episode[k] for k in ("digest_date", "state", "revision", "error")},
                  "published_revision": (episode["published"] or {}).get("revision"),
                  "can_preview": can_preview(episode)}
        timing = (episode["draft"].get("audio") or {}).get("timing", {})
        review = timing.get("recognition")
        if status["can_preview"] and review and timing.get("version", 0) >= 4:
            status["speech_review"] = {
                "replaced": timing["rephrased"], "shortened": timing["shortened"],
                "incomplete": any(review.get(k) for k in ("unaligned", "unavailable", "skipped")),
                "number_checks": [cue["start_seconds"] for cue in timing.get("number_review", [])],
            }
        return status

    @app.route("/admin/podcast/today", methods=["GET", "POST"])
    @require_role("admin")
    def podcast_today():
        service = jobs()
        day = service.latest_digest_day()
        if request.method == "POST":
            body = request.get_json(silent=True)
            if not isinstance(body, dict) or set(body) != {"digest_date"}:
                return response({"error": "请指定当期日报日期"}, 400)
            try:
                episode = service.generate_today(body["digest_date"])
            except PodcastError as exc:
                return response({"error": str(exc)}, 409)
        else:
            episode = service.get(day)
        return response({"digest_date": day, "today": today_status(episode)}, 202 if request.method == "POST" else 200)

    def preview(episode):
        draft = episode["draft"]
        release = episode["published"]
        return {
            **{key: episode[key] for key in ("digest_date", "guid", "state", "attempts", "revision",
                                             "error", "updated_at", "scheduled_at")},
            "title": draft.get("title"), "description": draft.get("description"), "transcript": draft.get("transcript"),
            "selected": draft.get("selected", []), "show_notes": show_notes(draft, public_site_origin())
            if "selected" in draft else "",
            "audio": draft.get("audio"), "estimated_seconds": draft.get("estimated_seconds"),
            "coverage": draft.get("coverage"),
            "copy_review": draft.get("copy_review"), "tts_speed": draft.get("tts_speed"), "section_counts": draft.get("section_counts", {}),
            "background": draft.get("background") if draft.get("settings", {}).get("background_music") else "",
            "preview_url": url_for("podcast_preview_audio", day=episode["digest_date"]) if can_preview(episode) else None,
            "published_revision": release["revision"] if release else None,
        }

    @app.route("/admin/podcast/settings", methods=["GET", "PUT", "PATCH"])
    @require_role("admin")
    def podcast_settings():
        updates = None
        if request.method in {"PUT", "PATCH"}:
            updates = request.get_json(silent=True)
            if not isinstance(updates, dict):
                return response({"error": "请求设置格式无效"}, 400)
        service = jobs()
        try:
            settings = service.settings(updates, partial=request.method == "PATCH")
            origin = public_site_origin()
            feed_url = r2_feed_url(service.distribution()) or (f"{origin}/podcast/feed.xml" if origin else "")
            day = service.latest_digest_day()
            return response({"settings": settings, "timezone": service.settings_timezone(),
                             "generate_at": generate_at(settings),
                             "latest_digest_day": day, "today": today_status(service.get(day)),
                             "feed_url": feed_url})
        except PodcastError as exc:
            return response({"error": str(exc)}, 400)

    @app.post("/admin/podcast/tts-config/models")
    @require_role("admin")
    def podcast_tts_config_models():
        try:
            return response({"models": tts_models(request.get_json(silent=True), get_podcast_config())})
        except ValueError as exc:
            return response({"error": str(exc)}, 400)

    @app.route("/admin/podcast/tts-config", methods=["GET", "PUT"])
    @require_role("admin")
    def podcast_tts_config():
        try:
            config = (get_podcast_config() if request.method == "GET"
                      else save_podcast_config(request.get_json(silent=True)))
            return response(public_config(config))
        except ValueError as exc:
            return response({"error": str(exc)}, 400)

    @app.route("/admin/podcast/asr-config", methods=["GET", "PUT"])
    @require_role("admin")
    def podcast_asr_config():
        updates = request.get_json(silent=True) if request.method == "PUT" else None
        if request.method == "PUT" and not isinstance(updates, dict):
            return response({"error": "语音识别设置格式无效"}, 400)
        try:
            return response(jobs().asr_settings(updates))
        except PodcastError as exc:
            return response({"error": str(exc)}, 400)

    @app.post("/admin/podcast/asr-config/models")
    @require_role("admin")
    def podcast_asr_models():
        try:
            return response({"models": jobs().asr_models(request.get_json(silent=True))})
        except PodcastError as exc:
            return response({"error": str(exc)}, 400)
        except ValueError as exc:
            return response({"error": str(exc)}, 502)

    @app.post("/admin/podcast/asr-config/test")
    @require_role("admin")
    def podcast_asr_test():
        service = jobs()
        asr = service._asr_config()
        if not asr:
            return response({"error": "请先保存 ASR 服务地址和 API 密钥"}, 409)
        voice = get_podcast_config()
        if not configured(voice):
            return response({"error": "请先保存并启用 Podcast 语音设置，用于合成测试短句"}, 409)
        text = "大家好，欢迎收听今天的新闻。"
        try:
            with TemporaryDirectory(prefix="raynews-asr-test-") as folder:
                root = Path(folder)
                path = PodcastAudio(root, {}, voice)._speech(root, text, attempts=1)
                count = probe_recognition(asr, path, text)
                return response({"ok": True, "timestamps": count})
        except (AudioError, OSError):
            return response({"error": "测试短句合成失败，请先测试 Podcast 语音服务"}, 502)
        except ValueError as exc:
            return response({"error": str(exc)}, 502)

    @app.route("/admin/podcast/distribution", methods=["GET", "PUT"])
    @require_role("admin")
    def podcast_distribution():
        updates = request.get_json(silent=True) if request.method == "PUT" else None
        if request.method == "PUT" and not isinstance(updates, dict):
            return response({"error": "发布设置格式无效"}, 400)
        service = jobs()
        try:
            config = service.distribution(updates)
        except (PodcastError, PodcastStorageError) as exc:
            return response({"error": str(exc)}, 400)
        origin = public_site_origin()
        email = rss_owner_email(config)
        ready = bool(origin and config["cover_url"] and email and r2_configured(config))
        remote_feed = r2_feed_url(config)
        return response({"settings": {key: value for key, value in config.items()
                                      if key not in {"access_key_id", "secret_access_key"}},
                         "has_credentials": bool(config["access_key_id"] and config["secret_access_key"]),
                         "ready": ready, "effective_owner_email": email,
                         "feed_url": remote_feed or (f"{origin}/podcast/feed.xml" if origin else ""),
                         "feed_sync": service.r2_feed_status(remote_feed) if remote_feed else None,
                         "latest": service.latest_scheduled_status()})

    @app.post("/admin/podcast/distribution/test")
    @require_role("admin")
    def podcast_distribution_test():
        config = jobs().distribution()
        if not r2_credentials_configured(config):
            return response({"error": "请先保存 R2 的 S3 API 地址、存储桶和访问密钥"}, 409)
        try:
            public_verified = test_bucket(config, storage_probe_audio())
        except PodcastStorageError as exc:
            return response({"error": str(exc)}, 409)
        except (AudioError, OSError):
            return response({"error": "无法生成 R2 测试音频"}, 503)
        return response({"ok": True, "public_verified": public_verified})

    @app.post("/admin/podcast/test")
    @require_role("admin")
    def podcast_test_audio():
        data = request.get_json(silent=True) if request.get_data() else {}
        try:
            audio = preview_speech(data, "你好。这里是全球每日新闻总结，正在测试播客语音。" + INTRO_TRANSITION,
                                   config_key=PODCAST_CONFIG_KEY)
            return Response(audio, mimetype=AUDIO_MIME, headers={"Cache-Control": "private, no-store"})
        except ValueError as exc:
            return response({"error": str(exc)}, 400)
        except TTSError as exc:
            return response({"error": str(exc), "code": exc.code, "detail": exc.admin_detail}, exc.status)
        except OSError:
            return response({"error": "暂时无法读取测试音频"}, 503)

    @app.get("/admin/podcast/episodes")
    @require_role("admin")
    def podcast_episodes():
        return response({"episodes": [{k: row[k] for k in ("digest_date", "state", "error", "revision", "updated_at")}
                                      for row in jobs().list()]})

    @app.route("/admin/podcast/episodes/<day>", methods=["GET", "POST"])
    @require_role("admin")
    def podcast_episode(day):
        if not valid_day(day):
            return response({"error": "日报日期格式无效"}, 400)
        service = jobs()
        if request.method == "GET":
            episode = service.get(day)
            return response(preview(episode)) if episode else response({"error": "节目不存在"}, 404)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return response({"error": "请求格式无效"}, 400)
        try:
            action = body.get("action")
            if action == "generate":
                service._require_ai()
                if not service.read_digest(day):
                    return response({"error": "该期没有已定稿的结构化日报"}, 409)
                episode = service.enqueue(day)
            elif action == "retry":
                episode = service.retry(day)
            elif action == "revise":
                episode = service.retry(day, revision=True, note=body.get("note", ""))
            elif action == "publish":
                episode = service.publish(day, public_site_origin())
            else:
                return response({"error": "节目操作无效"}, 400)
            return response(preview(episode), 200 if action == "publish" else 202)
        except (PodcastError, PodcastStorageError, AudioError) as exc:
            return response({"error": str(exc)}, 409)
        except OSError:
            return response({"error": "节目文件读取失败"}, 409)

    @app.get("/admin/podcast/episodes/<day>/audio")
    @require_role("admin")
    def podcast_preview_audio(day):
        service = jobs()
        episode = service.get(day) if valid_day(day) else None
        release = episode["published"] if episode else None
        if release and release["revision"] == episode["revision"] and release.get("audio_url"):
            result = redirect(release["audio_url"])
            result.headers["Cache-Control"] = "private, no-store"
            return result
        path = service.media_file(day, episode["draft"]) if can_preview(episode) else None
        if not path:
            return response({"error": "试听文件尚未生成"}, 404)
        result = send_file(path, mimetype=AUDIO_MIME, conditional=True)
        result.headers.update({"Cache-Control": "private, no-store", "Accept-Ranges": "bytes"})
        return result

    @app.get("/podcast/feed.xml")
    def podcast_feed():
        origin = public_site_origin()
        if not origin:
            return response({"error": "节目源尚未配置"}, 404)
        service = jobs()
        return Response(rss_feed(service.settings(), service.list(released=True), origin),
                        mimetype="application/rss+xml", headers={"Cache-Control": "public, max-age=60"})

    @app.get("/podcast/audio/<day>/<int:revision>.mp3")
    def podcast_public_audio(day, revision):
        service = jobs()
        release = service.release(day, revision, allow_newer=True) if valid_day(day) else None
        if release and release.get("audio_url"):
            return redirect(release["audio_url"])
        if release and release["revision"] != revision:
            return redirect(url_for("podcast_public_audio", day=day, revision=release["revision"]))
        path = service.media_file(day, release) if release else None
        if not path or path.stat().st_size != release["audio"]["size"]:
            return response({"error": "音频未发布或不可用"}, 404)
        result = send_file(path, mimetype=AUDIO_MIME, conditional=True, max_age=86400)
        result.headers["Accept-Ranges"] = "bytes"
        return result
