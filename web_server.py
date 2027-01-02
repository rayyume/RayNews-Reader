"""RayNews Web Server — auth, favorites, AI, settings via Flask."""

import base64
import os
import re
import sys
import json
import hashlib
import math
import shutil
import sqlite3
import threading
import time
import calendar
import datetime as _dt
import fcntl
import ipaddress
import uuid
import requests
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from zoneinfo import ZoneInfo

from ai_result_updates import ensure_result_versions, read_updates, track_generation, result_state

from bs4 import BeautifulSoup
from flask import Flask, request, jsonify, g
import email_templates
import ios_bindings
from notifier import render_notification_email_body, send_email

# Ensure the project root is on the path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from models import (
    get_db, create_registered_user, get_user, get_user_by_email, get_user_by_username,
    update_user, set_user_role_and_rotate_token_version,
    delete_user, rotate_token_version, list_users, get_first_admin_email, count_users,
    count_active_users_since,
    prune_access_log,
    verify_password, password_within_bcrypt_limit,
    admit_login_attempt, reset_login_failures,
    admit_register_attempt, reset_register_attempts,
    claim_invite_request, complete_invite_request,
    add_favorite, remove_favorite, get_favorites, get_all_favorite_article_ids, is_favorited,
    count_article_favorites,
    get_user_settings, set_user_settings,
    get_daily_summary_inapp_user_ids,
    get_app_state, set_app_state, set_app_state_values, advance_app_state_epoch,
    claim_app_state_flag,
    claim_app_state_incident,
    complete_app_state_incident_if_stable,
    get_system_ai_config, set_system_ai_config,
    create_invitation_code, generate_invitation_codes, list_unused_invitation_codes,
    InvitationCodeCollisionError,
    list_pending_invitations, delete_invitation_code, delete_invitation_code_by_code,
    add_notification, list_notifications,
    count_unread_notifications, mark_notification_read, mark_all_notifications_read,
    delete_notification, delete_all_notifications,
    publish_broadcast_atomically,
)
from ai_access import SERVICES, PREFERENCES, GENERATION_FLAGS, permissions as ai_permissions, access as ai_access, daily_enabled, set_permissions, generation_settings
from model_catalog import ai_models
from auth import init_auth, create_token, create_token_with_expiry, require_auth, require_role
from auth_validation import is_valid_email
from image_validation import detect_image_content_type
from ai_service import AIService, _redact_api_error, validate_ai_endpoint_base_url
from digest_engine import (MAX_DIGEST_EVENTS, SEMANTIC_CANDIDATE_LIMIT, SIGNAL_VERSION,
                           SNAPSHOT_VERSION, digest_quotas, normalize_signals, group_events, rank_events,
                           render_digest, prepare_digest_copy, finish_digest_copy, event_record, source_summary)
from digest_review import review_digest_selection, review_events
from daily_summary_config import (
    DAILY_SUMMARY_MAX_RETRIES, DAILY_SUMMARY_RETRY_INTERVAL_SECONDS, scheduled_ai_retry_delay,
    DEFAULT_HOUR as DAILY_SUMMARY_HOUR, DEFAULT_MINUTE as DAILY_SUMMARY_MINUTE,
    get_config as _stored_daily_summary_config, save_config as save_daily_summary_config,
)
from network_safety import UnsafeUrlError, assert_ai_endpoint_url, assert_public_http_url
from image_cache import (
    enqueue_article_image_prefetch, unpin_article_images,
    cache_mutation_guard, cache_stats, evict_article_images, evict_unreferenced_images, collect_image_urls, open_cache_connection, _url_hash,
)
from news_search import read_article_page
from news_schema import ensure_article_schema, ensure_article_title_columns, source_article_title
from public_urls import article_permalink, public_site_origin
from runtime_memory import runtime_memory_snapshot
from source_categories import (
    CATEGORY_NAMES, CATEGORY_ORDER, cleanup_stale_source_categories,
    category_definitions, save_category_template,
    save_publisher_domain, UNCATEGORIZED, valid_category,
    clamp_weighted, ensure_article_source_columns, ensure_article_sources,
    delete_source_metadata, init_source_categories,
    find_merge_target, maintain_source_categories, merge_source,
    publisher_source_for_domain,
    apply_article_source_labels,
    promote_user_source_settings,
    recent_titles_for_source, source_aliases_for_target, source_rows,
    update_source_category, extract_domains_from_html,
)


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _env_int(name: str, default: int, *, minimum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)).strip())
    except (AttributeError, TypeError, ValueError):
        value = default
    return max(minimum, value)


def _memory_monitor_config_from_env() -> dict[str, bool | int]:
    """Parse monitor settings without allowing invalid values or a hot loop."""
    return {
        "enabled": _env_bool("MEMORY_MONITOR_ENABLED", True),
        "interval_seconds": _env_int(
            "MEMORY_MONITOR_INTERVAL_SECONDS", 60, minimum=10
        ),
        "warn_mb": _env_int("MEMORY_WARN_MB", 768, minimum=1),
    }


_MEMORY_MONITOR_CONFIG = _memory_monitor_config_from_env()
MEMORY_MONITOR_ENABLED = bool(_MEMORY_MONITOR_CONFIG["enabled"])
MEMORY_MONITOR_INTERVAL_SECONDS = int(_MEMORY_MONITOR_CONFIG["interval_seconds"])
MEMORY_WARN_MB = int(_MEMORY_MONITOR_CONFIG["warn_mb"])
MEMORY_WARN_BYTES = MEMORY_WARN_MB * 1024 * 1024

AUTO_SUMMARY_BATCH_LIMIT = int(os.environ.get("AUTO_SUMMARY_BATCH_LIMIT", "20"))
AUTO_SUMMARY_INTERVAL_SECONDS = int(os.environ.get("AUTO_SUMMARY_INTERVAL_SECONDS", "30"))
AUTO_TRANSLATION_BATCH_LIMIT = int(os.environ.get("AUTO_TRANSLATION_BATCH_LIMIT", "5"))
AUTO_TRANSLATION_INTERVAL_SECONDS = int(os.environ.get("AUTO_TRANSLATION_INTERVAL_SECONDS", "30"))
AUTO_TRANSLATION_SCAN_LIMIT = int(os.environ.get("AUTO_TRANSLATION_SCAN_LIMIT", "1000"))
TRANSLATION_REPAIR_WINDOW_SECONDS = int(os.environ.get("TRANSLATION_REPAIR_WINDOW_SECONDS", str(6 * 3600)))
STALE_TRANSLATION_SCAN_HORIZON_DAYS = int(os.environ.get("STALE_TRANSLATION_SCAN_HORIZON_DAYS", "30"))
RECENT_FULLTEXT_UPGRADE_DAYS = int(os.environ.get("RECENT_FULLTEXT_UPGRADE_DAYS", "3"))
AUTO_TITLE_PROCESS_BATCH_LIMIT = int(os.environ.get("AUTO_TITLE_PROCESS_BATCH_LIMIT", "20"))
AUTO_TITLE_PROCESS_INTERVAL_SECONDS = int(os.environ.get("AUTO_TITLE_PROCESS_INTERVAL_SECONDS", "10"))
AUTO_TITLE_PROCESS_SCAN_LIMIT = int(os.environ.get("AUTO_TITLE_PROCESS_SCAN_LIMIT", "1000"))
AUTO_SOURCE_CLASSIFY_BATCH_LIMIT = int(os.environ.get("AUTO_SOURCE_CLASSIFY_BATCH_LIMIT", "50"))
AUTO_SOURCE_CLASSIFY_INTERVAL_SECONDS = int(os.environ.get("AUTO_SOURCE_CLASSIFY_INTERVAL_SECONDS", "60"))
TELEGRAM_EMBED_TIMEOUT_SECONDS = int(os.environ.get("TELEGRAM_EMBED_TIMEOUT_SECONDS", "12"))
# Server digest settings live in app_state; legacy environment values seed the time.
DAILY_SUMMARY_WINDOW_MINUTES = int(os.environ.get("DAILY_SUMMARY_WINDOW_MINUTES", "10"))
TITLE_SUMMARY_MAX_CHARS = int(os.environ.get("TITLE_SUMMARY_MAX_CHARS", "30"))
TITLE_SUMMARY_MAX_WEIGHT = TITLE_SUMMARY_MAX_CHARS * 2
# The list UI already CSS-clamps titles to 2 lines with an ellipsis
# (frontend .item-title: -webkit-line-clamp:2), so there's no display reason
# to hard-reject a summary just for running over TITLE_SUMMARY_MAX_CHARS —
# doing so only forced AI/regex gymnastics (dropped details, brittle
# punctuation-splitting fallbacks) to hit an arbitrary target. This backstop
# instead only catches genuinely broken output (e.g. the AI ignoring the
# "shorten" instruction and returning most of the article).
TITLE_SUMMARY_MAX_WEIGHT_HARD = TITLE_SUMMARY_MAX_WEIGHT * 3
# Aspirational lower bound communicated to the LLM in the shortening prompt.
TITLE_SUMMARY_PROMPT_MIN_CHARS = int(os.environ.get("TITLE_SUMMARY_PROMPT_MIN_CHARS", "18"))
# Hard floor enforced by the validator. Kept well below the prompt's target so
# legitimately short titles aren't rejected; the real defense against
# attribution-only junk (e.g. "据FT报道") is _shares_title_signal below.
TITLE_SUMMARY_MIN_CHARS = int(os.environ.get("TITLE_SUMMARY_MIN_CHARS", "6"))
TITLE_SUMMARY_MIN_WEIGHT = TITLE_SUMMARY_MIN_CHARS * 2
TITLE_SUMMARY_MAX_TOTAL_CHARS = int(os.environ.get("TITLE_SUMMARY_MAX_TOTAL_CHARS", "40"))
# Only *trigger* the extra AI shortening pass once a title runs meaningfully
# past the target length — not the moment it crosses it by a character or two.
# The target (TITLE_SUMMARY_MAX_CHARS) is still what the prompt asks the model
# to aim for; this ratio just avoids spending an AI call to trim a 31-char
# title down to 30 (the list UI CSS-clamps to 2 lines anyway).
TITLE_SUMMARY_TRIGGER_RATIO = float(os.environ.get("TITLE_SUMMARY_TRIGGER_RATIO", "1.3"))
TITLE_SUMMARY_TRIGGER_CJK = int(TITLE_SUMMARY_MAX_CHARS * TITLE_SUMMARY_TRIGGER_RATIO)
TITLE_SUMMARY_TRIGGER_TOTAL = int(TITLE_SUMMARY_MAX_TOTAL_CHARS * TITLE_SUMMARY_TRIGGER_RATIO)
# ─── App Setup ────────────────────────────────────────────────

MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BODY_BYTES


@app.before_request
def begin_request_timing():
    supplied = request.headers.get('X-Request-ID', '')
    g.request_id = supplied if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', supplied) else uuid.uuid4().hex
    g.request_started = time.monotonic()


@app.after_request
def finish_request_timing(response):
    elapsed = (time.monotonic()-getattr(g, 'request_started', time.monotonic()))*1000
    response.headers['X-Request-ID'] = g.request_id
    response.headers['Server-Timing'] = f'app;dur={elapsed:.3f}'
    # Route templates have bounded cardinality and contain no query credentials.
    app.logger.info('request_id=%s route=%s status=%s duration_ms=%.3f',
                    g.request_id, str(request.url_rule or 'unmatched'), response.status_code, elapsed)
    if request.path.startswith('/ai/result'):
        response.headers['Cache-Control'] = 'private, no-store'
    return response


# ─── JSON error handler — prevent HTML responses on errors ─────
@app.after_request
def protect_ai_responses(response):
    if request.path.startswith(("/ai/", "/settings", "/auth/users", "/auth/ios/", "/admin/system-ai-config", "/admin/ai-generation", "/admin/daily-summary-config")):
        response.headers["Cache-Control"] = "private, no-store"
    return response


@app.errorhandler(Exception)
def handle_exception(e):
    """Return JSON for all unhandled exceptions instead of HTML."""
    from flask import jsonify as _jsonify
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return _jsonify({"error": e.description}), e.code or 500
    app.logger.exception(
        "Unhandled exception during %s %s",
        request.method,
        request.path,
    )
    return _jsonify({"error": "internal server error"}), 500

DATA_DIR = os.environ.get("DATA_DIR", "/app/data")

# Secret key: from env or persisted under DATA_DIR.
SECRET_KEY = os.environ.get("RAYNEWS_SECRET")
if not SECRET_KEY:
    from pathlib import Path
    import secrets
    secret_file = Path(DATA_DIR) / "raynews_secret"
    try:
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        if secret_file.exists():
            SECRET_KEY = secret_file.read_text(encoding="utf-8").strip()
        if not SECRET_KEY:
            SECRET_KEY = secrets.token_hex(32)
            secret_file.write_text(SECRET_KEY, encoding="utf-8")
        print(f"[web] Using persisted RAYNEWS_SECRET from {secret_file}")
    except Exception as exc:
        SECRET_KEY = secrets.token_hex(32)
        print(f"[web] Could not persist RAYNEWS_SECRET ({type(exc).__name__}); using an ephemeral key")

init_auth(SECRET_KEY)


def _admin_email_address() -> str:
    return (os.environ.get("RAYNEWS_ADMIN_EMAIL") or get_first_admin_email() or "").strip()


def _trusted_proxy_networks():
    """Return configured direct-peer networks allowed to supply X-Real-IP."""
    raw = os.environ.get("TRUSTED_PROXY_PREFIXES") or "127.0.0.1/32,::1/128"
    networks = []
    for prefix in raw.split(","):
        try:
            networks.append(ipaddress.ip_network(prefix.strip(), strict=False))
        except ValueError:
            continue
    return networks


def _trusted_client_ip() -> str:
    """Use X-Real-IP only when the direct peer is a trusted proxy."""
    remote = (request.remote_addr or "").strip()
    try:
        remote_ip = ipaddress.ip_address(remote)
    except ValueError:
        remote_ip = None

    if remote_ip is not None and any(
        remote_ip in network for network in _trusted_proxy_networks()
    ):
        real_ip = (request.headers.get("X-Real-IP") or "").strip()
        try:
            return str(ipaddress.ip_address(real_ip))
        except ValueError:
            pass
    return str(remote_ip) if remote_ip is not None else (remote or "unknown")


def _rate_limited_response(retry_after: int):
    retry_after = max(1, int(retry_after))
    response = jsonify({
        "error": "too many requests; please retry later",
        "retry_after": retry_after,
    })
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response


def _send_registration_notice(user: dict) -> bool:
    """Notify the admin after a user successfully registers. Never blocks registration."""
    api_key = os.environ.get("RESEND_API_KEY", "")
    admin_email = _admin_email_address()
    if not api_key or not admin_email:
        return False
    from_email = os.environ.get("RAYNEWS_FROM_EMAIL") or ""
    try:
        from notifier import send_email
        html = email_templates.registration(user)
        send_email(
            api_key,
            admin_email,
            f"RayNews 新用户注册 — {user.get('email', '')}",
            html,
            from_name="RayNews",
            from_email=from_email,
        )
        return True
    except Exception as exc:
        print(f"[web] Failed to send registration notice: {exc}")
        return False


# ─── Auth Routes ──────────────────────────────────────────────

@app.route("/auth/register", methods=["POST"])
def register():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    nickname = (data.get("nickname") or "").strip()
    invite_code = (data.get("invite_code") or "").strip().upper()

    if not email or not password or not nickname:
        return jsonify({"error": "email, username and password required"}), 400
    if not is_valid_email(email):
        return jsonify({"error": "invalid email format"}), 400
    if len(password) < 6:
        return jsonify({"error": "password must be at least 6 characters"}), 400
    if not password_within_bcrypt_limit(password):
        return jsonify({
            "error": "password must be at most 72 UTF-8 bytes",
        }), 400

    client_ip = _trusted_client_ip()
    admitted, retry_after = admit_register_attempt(client_ip)
    if not admitted:
        return _rate_limited_response(retry_after)

    user, is_initial_admin = create_registered_user(
        email,
        password,
        nickname,
        invite_code,
    )
    if user is None:
        if nickname and get_user_by_username(nickname):
            return jsonify({"error": "username already taken"}), 409
        if get_user_by_email(email):
            return jsonify({"error": "email already registered"}), 409
        if not invite_code:
            return jsonify({"error": "invitation code required. Go to Settings → Request Invite"}), 400
        return jsonify({"error": "invalid or expired invitation code"}), 400


    reset_register_attempts(client_ip)

    admin_notified = _send_registration_notice(user) if not is_initial_admin else False

    token = create_token(user["id"], user["role"], user["token_version"])
    return jsonify({"token": token, "user": user, "admin_notified": admin_notified}), 201


@app.route("/auth/request-invite", methods=["POST"])
def request_invite():
    """Generate an 8-char invitation code and email it to the admin."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "email required"}), 400
    if not is_valid_email(email):
        return jsonify({"error": "invalid email format"}), 400

    # Check if already registered
    if get_user_by_email(email):
        return jsonify({"error": "email already registered"}), 409

    # Verify the email service is actually usable *before* persisting a code,
    # so a config problem never leaves a valid-but-undelivered invitation
    # sitting in the pending-review list.
    api_key = os.environ.get("RESEND_API_KEY", "")
    if not api_key or not os.environ.get("RAYNEWS_FROM_EMAIL", "").strip():
        return jsonify({"error": "email service not configured. Contact admin."}), 500
    admin_email = (os.environ.get("RAYNEWS_ADMIN_EMAIL") or get_first_admin_email() or "").strip()
    if not admin_email:
        return jsonify({"error": "admin email is not configured."}), 500
    from_email = os.environ.get("RAYNEWS_FROM_EMAIL") or ""

    reservation_token, retry_after = claim_invite_request(email)
    if reservation_token is None:
        return _rate_limited_response(retry_after)

    from notifier import EmailDeliveryRejected
    code = None
    try:
        code = create_invitation_code(email)
        from notifier import send_email
        html = email_templates.invitation(email, code)
        send_email(api_key, admin_email,
                   f"RayNews 新用户邀请 — {email}",
                   html, from_name="RayNews", from_email=from_email,
                   idempotency_key=reservation_token)
    except EmailDeliveryRejected as e:
        print(f"[web] Failed to send invite email: {e}")
        if code is not None:
            delete_invitation_code_by_code(code)
        complete_invite_request(
            email,
            reservation_token,
            succeeded=False,
        )
        return jsonify({"error": "邮件发送失败，请稍后重试"}), 500
    except Exception as e:
        # A timeout, disconnect, malformed success response, or unexpected
        # transport failure may happen after Resend accepted the message.
        # Preserve both the code and the one-minute reservation. An immediate
        # retry is therefore rate-limited; a later application gets a new
        # idempotency key and atomically invalidates this code.
        print(f"[web] Invite email delivery status is uncertain: {e}")
        return jsonify({
            "error": "邮件发送状态未确认，请稍后重试",
        }), 503

    complete_invite_request(email, reservation_token, succeeded=True)
    return jsonify({"ok": True, "message": "邀请码已发送至管理员邮箱，请等待审核"}), 201


def _check_login(data):
    if not isinstance(data, dict):
        return None, (jsonify(error="invalid credentials"), 400)
    login_val = data.get("login") or data.get("email") or ""
    password = data.get("password") or ""
    if not isinstance(login_val, str) or not isinstance(password, str):
        return None, (jsonify(error="invalid credentials"), 400)
    login_val = login_val.strip()
    client_ip = _trusted_client_ip()

    admitted, retry_after = admit_login_attempt(client_ip, login_val)
    if not admitted:
        return None, _rate_limited_response(retry_after)

    # Try email first (case-insensitive), then username (case-sensitive)
    user = get_user_by_email(login_val.lower())
    if not user:
        user = get_user_by_username(login_val)
    if not user or not verify_password(password, user["password"]):
        return None, (jsonify({"error": "invalid email/username or password"}), 401)

    reset_login_failures(client_ip, login_val)
    user.pop("password", None)
    return user, None


@app.route("/auth/login", methods=["POST"])
def login():
    user, error = _check_login(request.get_json(silent=True) or {})
    if error is not None:
        return error
    token = create_token(user["id"], user["role"], user["token_version"])
    return jsonify(token=token, user=user)


@app.get("/auth/ios/capabilities")
def ios_capabilities():
    return jsonify(product="RayNews", protocol_version=1, capabilities=["bind", "revoke"])


@app.post("/auth/ios/bind")
def ios_bind():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="invalid binding"), 400
    installation = data.get("installation_secret")
    operation = data.get("operation_id")
    if (not isinstance(data.get("login"), str) or not data["login"].strip()
            or not isinstance(data.get("password"), str) or not data["password"]
            or not isinstance(installation, str) or not re.fullmatch("[0-9a-f]{64}", installation)
            or not isinstance(operation, str) or not re.fullmatch("[0-9a-f]{32}", operation)):
        return jsonify(error="invalid binding"), 400
    user, error = _check_login(data)
    if error is not None:
        return error
    try:
        binding = ios_bindings.bind(user, installation, operation, _daily_summary_now())
    except ios_bindings.BindingConflict as exc:
        return jsonify(error="binding conflict", code=str(exc)), 409
    token, expires_at = create_token_with_expiry(
        user["id"], user["role"], user["token_version"], binding_id=binding["id"],
    )
    return jsonify(token=token, expires_at=expires_at, user=user, binding=binding)


@app.get("/auth/ios/bindings")
@require_auth
def ios_devices():
    return jsonify(items=ios_bindings.list_bindings(g.user_id))


@app.delete("/auth/ios/bindings/<binding_id>")
@require_auth
def ios_revoke(binding_id):
    if not ios_bindings.revoke(g.user_id, binding_id):
        return jsonify(error="not found"), 404
    return jsonify(ok=True)


@app.route("/auth/me", methods=["GET"])
@require_auth
def me():
    user = get_user(g.user_id)
    if not user:
        return jsonify({"error": "user not found"}), 404
    return jsonify(user)


@app.route("/auth/me", methods=["PUT"])
@require_role("user", "admin")
def update_me():
    data = request.get_json(silent=True) or {}
    allowed = {k: data[k] for k in ("nickname",) if k in data}
    user = update_user(g.user_id, **allowed)
    return jsonify(user) if user else (jsonify({"error": "not found"}), 404)


# ─── Avatar Upload ─────────────────────────────────────────

AVATARS_DIR = os.path.join(DATA_DIR, "avatars")
AVATAR_MAX_SIZE = 500 * 1024  # 500KB
ALLOWED_AVATAR_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}


@app.route("/auth/me/avatar", methods=["PUT"])
@require_role("user", "admin")
def upload_avatar():
    """Upload avatar as base64 data URL. Saves to data/avatars/{user_id}.{ext}."""
    data = request.get_json(silent=True) or {}
    image_data = data.get("image", "")

    if not image_data:
        return jsonify({"error": "image required"}), 400

    # Parse data URL: data:image/{type};base64,{data}
    if not image_data.startswith("data:"):
        return jsonify({"error": "invalid image format"}), 400

    try:
        header, raw = image_data.split(",", 1)
        mime = header.split(";")[0].split(":", 1)[1]  # e.g. image/jpeg
        ext = ALLOWED_AVATAR_TYPES.get(mime)
        if not ext:
            return jsonify({"error": "unsupported image type (jpg/png/gif/webp only)"}), 400

        raw_bytes = base64.b64decode(raw, validate=True)
        actual_mime = detect_image_content_type(raw_bytes)
        if actual_mime is None or actual_mime != mime:
            return jsonify({"error": "image content does not match declared type"}), 400
        ext = ALLOWED_AVATAR_TYPES[actual_mime]

        if len(raw_bytes) > AVATAR_MAX_SIZE:
            return jsonify({"error": "image too large (max 500KB)"}), 400

        # Ensure avatars directory exists
        os.makedirs(AVATARS_DIR, exist_ok=True)

        # Build filename: user_id with proper extension
        old_paths = [
            os.path.join(AVATARS_DIR, f"{g.user_id}.{old_ext}")
            for old_ext in ALLOWED_AVATAR_TYPES.values()
        ]
        new_path = os.path.join(AVATARS_DIR, f"{g.user_id}.{ext}")

        # Remove old avatar files with different extension
        for p in old_paths:
            if p != new_path and os.path.exists(p):
                os.remove(p)

        # Write new avatar
        with open(new_path, "wb") as f:
            f.write(raw_bytes)

        import time
        avatar_url = f"/avatars/{g.user_id}.{ext}?v={int(time.time())}"
        update_user(g.user_id, avatar_url=avatar_url)

        return jsonify({"avatar_url": avatar_url}), 200

    except (ValueError, IndexError, base64.binascii.Error) as e:
        return jsonify({"error": "invalid image data"}), 400


# ─── Admin Routes ─────────────────────────────────────────────

@app.route("/auth/users", methods=["GET"])
@require_role("admin")
def admin_list_users():
    users = list_users()
    for user in users:
        user["ai_permissions"] = ai_permissions(user["id"])
    return jsonify({
        "users": users,
        "total": len(users),
        "active_7d": count_active_users_since(7),
    })


@app.route("/auth/users/<int:user_id>", methods=["DELETE"])
@require_role("admin")
def admin_delete_user(user_id):
    if user_id == g.user_id:
        return jsonify({"error": "cannot delete yourself"}), 400
    ok = delete_user(user_id)
    if ok:
        return jsonify({"ok": True}), 200
    return jsonify({"error": "not found"}), 404


@app.route("/auth/users/<int:user_id>/role", methods=["PUT"])
@require_role("admin")
def admin_set_role(user_id):
    data = request.get_json(silent=True) or {}
    new_role = data.get("role")
    if new_role not in ("user", "admin"):
        return jsonify({"error": "invalid role"}), 400
    if user_id == g.user_id:
        return jsonify({"error": "cannot change your own role"}), 400
    user = set_user_role_and_rotate_token_version(user_id, new_role)
    if not user:
        return jsonify({"error": "not found"}), 404
    return jsonify(user)


@app.route("/auth/users/<int:user_id>/revoke-tokens", methods=["POST"])
@require_role("admin")
def admin_revoke_tokens(user_id):
    if rotate_token_version(user_id):
        return jsonify({"ok": True}), 200
    return jsonify({"error": "not found"}), 404


@app.route("/auth/invitation-codes", methods=["GET", "POST"])
@require_role("admin")
def admin_invitation_codes():
    if request.method == "POST":
        data = request.get_json(silent=True)
        try:
            codes = generate_invitation_codes(data.get("count") if isinstance(data, dict) else None)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except InvitationCodeCollisionError:
            return jsonify({"error": "邀请码生成冲突，本批未生成，请重试",
                            "code": "invitation_code_collision"}), 503
        response = jsonify({"codes": codes})
        response.status_code = 201
    else:
        response = jsonify({"codes": list_unused_invitation_codes()})
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/auth/pending-invitations", methods=["GET"])
@require_role("admin")
def admin_list_pending_invitations():
    """Invite-code requests that haven't been used to complete registration yet."""
    pending = list_pending_invitations()
    return jsonify({"invitations": pending, "total": len(pending)})


@app.route("/auth/pending-invitations/<int:invitation_id>", methods=["DELETE"])
@require_role("admin")
def admin_revoke_pending_invitation(invitation_id):
    ok = delete_invitation_code(invitation_id)
    if ok:
        return jsonify({"ok": True}), 200
    return jsonify({"error": "not found"}), 404


@app.post("/admin/system-ai-config/models")
@require_role("admin")
def system_ai_config_models():
    try:
        return jsonify({"models": ai_models(request.get_json(silent=True), get_system_ai_config())})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/admin/system-ai-config", methods=["GET"])
@require_role("admin")
def admin_get_system_ai_config():
    config = get_system_ai_config()
    safe = dict(config)
    safe["has_api_key"] = bool(safe.get("api_key"))
    safe.pop("api_key", None)
    return jsonify(safe)


@app.route("/admin/system-ai-config", methods=["PUT"])
@require_role("admin")
def admin_set_system_ai_config():
    try:
        data = request.get_json(silent=True) or {}
        existing = get_system_ai_config()
        api_key = data.get("api_key", "")
        if "****" in api_key:
            if existing.get("api_key"):
                data["api_key"] = existing["api_key"]
            else:
                data.pop("api_key", None)
        try:
            effective_endpoint = data.get("endpoint", existing.get("endpoint", ""))
            enabled = data.get("enabled", existing.get("enabled"))
            if effective_endpoint != "" or enabled:
                assert_ai_endpoint_url(effective_endpoint)
                validate_ai_endpoint_base_url(effective_endpoint)
            if enabled and not all(str(data.get(k, existing.get(k)) or "").strip() for k in ("model", "api_key")):
                return jsonify({"error": "启用 AI 前请填写模型和 API 密钥"}), 400
        except (UnsafeUrlError, ValueError):
            return jsonify({"error": "AI endpoint must be a public HTTP(S) URL"}), 400
        config = set_system_ai_config(**data)
        # A new key/endpoint deserves a clean slate: without this, the previous
        # config's `alerted` flag would mute the alert for an equally broken one.
        _reset_system_ai_health()
        safe = dict(config)
        safe["has_api_key"] = bool(safe.get("api_key"))
        safe.pop("api_key", None)
        return jsonify(safe)
    except Exception:
        app.logger.exception("Failed to update system AI configuration")
        return jsonify({"error": "internal server error"}), 500


# ─── Favorites API ─────────────────────────────────────────

NEWS_DB = os.path.join(DATA_DIR, "news.db")


def _news_db_connect() -> sqlite3.Connection:
    """Open news.db with the busy semantics every other writer already uses.

    The fetcher commits a streaming batch every couple of seconds and holds the
    write lock while it does. Without an explicit timeout these connections take
    sqlite3's 5s default and surface a hard "database is locked" mid-cycle, so
    match the timeout=30 / busy_timeout=30000 pairing used by fetcher.py,
    refresh_server.py and models.py.
    """
    conn = sqlite3.connect(NEWS_DB, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def _news_db_conn():
    conn = _news_db_connect()
    try:
        yield conn
    finally:
        conn.close()


def _ensure_news_schema(conn: sqlite3.Connection, *, force: bool = False) -> None:
    # A schema upgrade is a read-then-write sequence (PRAGMA followed by
    # ALTER TABLE), so concurrent request connections must not run it in
    # parallel.  Keep the guard here rather than only in _get_news_db():
    # _get_article_meta and maintenance routes also invoke this helper.
    #
    # ensure_article_schema() opens BEGIN IMMEDIATE — SQLite's exclusive write
    # lock — before it can even read PRAGMA table_info. Werkzeug serves every
    # request on a brand new thread, so a purely thread-local connection means a
    # fresh connection (and a fresh migration pass) per request: every request
    # would contend for the write lock just to confirm nothing changed. Latch it
    # per database path instead, the same way models.get_db() guards the app
    # database. Keying on the path rather than a bare bool keeps this correct
    # when a test repoints NEWS_DB at a fresh file.
    db_path = os.path.abspath(NEWS_DB)
    with _news_schema_lock:
        if db_path in _news_schema_ready_paths and not force:
            return
        ensure_article_schema(conn)
        # Only latch once `articles` exists. A news.db file can be present before
        # the fetcher has created the table (schema migration then has nothing to
        # upgrade), and the real column migration still has to run afterwards.
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'articles'"
        ).fetchone():
            _news_schema_ready_paths.add(db_path)


def _original_article_meta(item):
    item["title"] = source_article_title(item)
    return item


def _get_article_meta(article_id: int) -> dict | None:
    """Fetch article title/source/date/thumb from news.db by id."""
    if not os.path.exists(NEWS_DB):
        return None
    try:
        with _news_db_conn() as conn:
            _ensure_news_schema(conn)
            row = conn.execute(
                "SELECT id, title, original_title, title_source, COALESCE(NULLIF(group_source, ''), source) AS source, "
                "       feed_source, group_source, publisher_domain, origin_source, "
                "       date, time, thumb, has_full_content, timestamp "
                "FROM articles WHERE id = ?",
                (article_id,),
            ).fetchone()
            if row:
                return apply_article_source_labels(conn, [_original_article_meta(dict(row))])[0]
        return None
    except Exception:
        return None


# One SQLite connection per request-handling thread. Werkzeug's threaded server hands
# each request its own thread; a single process-wide connection shared across them meant
# several threads driving one connection's cursors — and, worse, one connection-wide
# transaction — concurrently. An admin write on /admin/* could then interleave with
# another thread's read or commit and corrupt transaction state ("cannot commit - no
# transaction"), surface a half-written row (dirty read), or hit "database is locked".
# A thread-local connection is the sqlite3-recommended pattern: each thread owns its own
# and it's finalized when the thread ends. WAL mode (set by the fetcher) lets these
# coexist cleanly — concurrent readers never block and writers serialize at the SQLite
# level rather than clobbering a shared Python-level transaction.
_news_conn_local = threading.local()
# Schema checks can add columns for databases created by older releases.  Each
# request thread owns its connection, but SQLite's PRAGMA-then-ALTER sequence
# must still be serialized in this process: otherwise concurrent first-use
# connections can all see a missing column and race to add it.
_news_schema_lock = threading.RLock()
# Database paths whose migration has already run in this process. See
# _ensure_news_schema() for why this must not be re-run per connection.
_news_schema_ready_paths: set[str] = set()


def _get_news_db():
    """Per-thread persistent connection to news.db for batch queries."""
    conn = getattr(_news_conn_local, "conn", None)
    db_path = os.path.abspath(NEWS_DB)
    # A cached connection to a different file is stale (tests repoint NEWS_DB);
    # drop it rather than answering queries against the previous database.
    if conn is not None and getattr(_news_conn_local, "path", None) != db_path:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        conn = None
        _news_conn_local.conn = None
        _news_conn_local.path = None
    if conn is None and os.path.exists(NEWS_DB):
        conn = _news_db_connect()
        _ensure_news_schema(conn)
        _news_conn_local.conn = conn
        _news_conn_local.path = db_path
    return conn


def _get_article_meta_batch(article_ids: list[int]) -> dict[int, dict]:
    """Fetch metadata for multiple articles at once."""
    if not article_ids:
        return {}
    conn = _get_news_db()
    if not conn:
        return {}
    try:
        placeholders = ",".join("?" * len(article_ids))
        rows = conn.execute(
            "SELECT id, title, original_title, title_source, COALESCE(NULLIF(group_source, ''), source) AS source, "
            "       feed_source, group_source, publisher_domain, origin_source, "
            f"      date, time, thumb, has_full_content, timestamp FROM articles WHERE id IN ({placeholders})",
            article_ids,
        ).fetchall()
        items = apply_article_source_labels(conn, [_original_article_meta(dict(r)) for r in rows])
        return {item["id"]: item for item in items}
    except Exception:
        return {}


def _fetch_article_images(article_id: int) -> dict | None:
    conn = _get_news_db()
    if not conn:
        return None
    try:
        row = conn.execute(
            "SELECT id, thumb, body_html FROM articles WHERE id = ?",
            (article_id,),
        ).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def _pin_favorite_article_images(article_id: int):
    article = _fetch_article_images(article_id)
    if not article:
        return
    enqueue_article_image_prefetch(
        article_id,
        article.get("body_html"),
        article.get("thumb"),
        pinned=True,
    )


def _pin_favorite_articles_images(article_ids: list[int]):
    for article_id in article_ids:
        _pin_favorite_article_images(article_id)


def _pin_existing_favorite_images_on_startup():
    try:
        article_ids = get_all_favorite_article_ids()
        if not article_ids:
            return
        print(f"[image-cache] Pinning images for {len(article_ids)} existing favorite article(s)")
        _pin_favorite_articles_images(article_ids)
        print("[image-cache] Existing favorite image pinning finished")
    except Exception as exc:
        print(f"[image-cache] Existing favorite image pinning failed: {exc}")


import sqlite3


@app.route("/favorites", methods=["GET"])
@require_role("user", "admin")
def list_favorites():
    """List user's favorites with article metadata."""
    favs = get_favorites(g.user_id)
    article_ids = [f["article_id"] for f in favs]
    if article_ids:
        threading.Thread(target=_pin_favorite_articles_images, args=(article_ids,), daemon=True).start()
    articles = _get_article_meta_batch(article_ids)
    items = []
    for f in favs:
        meta = articles.get(f["article_id"])
        if meta:
            items.append({
                "article_id": f["article_id"],
                "created_at": f["created_at"],
                "title": meta["title"],
                "original_title": meta.get("original_title", ""),
                "source": meta["source"],
                "display_source": meta["display_source"],
                "display_source_key": meta["display_source_key"],
                "source_curated": meta["source_curated"],
                "source_labels_read_at": meta["source_labels_read_at"],
                "feed_source": meta.get("feed_source", meta["source"]),
                "origin_source": meta.get("origin_source", ""),
                "date": meta["date"],
                "time": meta["time"],
                "thumb": meta["thumb"],
                "has_full_content": meta["has_full_content"],
            })
    return jsonify({"items": items, "total": len(items)})


@app.route("/favorites", methods=["POST"])
@require_role("user", "admin")
def add_favorite_route():
    data = request.get_json(silent=True) or {}
    article_id = data.get("article_id")
    if not article_id or not isinstance(article_id, int):
        return jsonify({"error": "article_id required (int)"}), 400
    fav = add_favorite(g.user_id, article_id)
    if fav is None:
        return jsonify({"error": "already favorited"}), 409
    threading.Thread(target=_pin_favorite_article_images, args=(article_id,), daemon=True).start()
    return jsonify({"ok": True, "favorite": fav}), 201


@app.route("/favorites/<int:article_id>", methods=["DELETE"])
@require_role("user", "admin")
def remove_favorite_route(article_id):
    ok = remove_favorite(g.user_id, article_id)
    if ok:
        if count_article_favorites(article_id) == 0:
            threading.Thread(target=unpin_article_images, args=(article_id,), daemon=True).start()
        return jsonify({"ok": True}), 200
    return jsonify({"error": "not found"}), 404


@app.route("/favorites/<int:article_id>/status", methods=["GET"])
@require_role("user", "admin")
def favorite_status(article_id):
    return jsonify({"favorited": is_favorited(g.user_id, article_id)})


# ─── In-App Notifications ─────────────────────────────────────

@app.route("/notifications", methods=["GET"])
@require_role("user", "admin")
def list_notifications_route():
    """User's in-app notifications, newest first, with unread count.

    Bodies are small plain text, so the list payload carries them inline —
    no separate detail endpoint needed.
    """
    response = jsonify({
        "items": list_notifications(g.user_id),
        "unread": count_unread_notifications(g.user_id),
    })
    # Notification data is user-specific and changes immediately after a
    # broadcast. Never let a browser or intermediary reuse an older empty
    # response for the same authenticated URL.
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/notifications/<int:nid>/read", methods=["POST"])
@require_role("user", "admin")
def mark_notification_read_route(nid):
    # Idempotent: marking an already-read (or unknown) row is not an error;
    # the client only cares about the resulting unread count.
    mark_notification_read(g.user_id, nid)
    return jsonify({"ok": True, "unread": count_unread_notifications(g.user_id)})


@app.route("/notifications/read-all", methods=["POST"])
@require_role("user", "admin")
def mark_all_notifications_read_route():
    mark_all_notifications_read(g.user_id)
    return jsonify({"ok": True, "unread": count_unread_notifications(g.user_id)})


@app.route("/notifications/<int:nid>", methods=["DELETE"])
@require_role("user", "admin")
def delete_notification_route(nid):
    delete_notification(g.user_id, nid)
    return jsonify({"ok": True, "unread": count_unread_notifications(g.user_id)})


@app.route("/notifications", methods=["DELETE"])
@require_role("user", "admin")
def delete_all_notifications_route():
    delete_all_notifications(g.user_id)
    return jsonify({"ok": True, "unread": 0})


NOTIF_BROADCAST_BODY_MAX = 20000


def _broadcast_notification_emails(
    broadcast_id, user_ids, title, body, fmt="plain",
):
    """Fan out an email copy of a broadcast to each user (best-effort, in a
    background thread — mass send must not block the publish request).

    Each send carries a per-(broadcast, user) Resend idempotency key as a
    second line of defense — the caller (admin_broadcast_notification) never
    launches this thread twice for the same broadcast_id, but this way even a
    duplicate call can't actually double-send."""
    for uid in user_ids:
        try:
            _send_notification_email(
                uid, title, body,
                idempotency_key=f"broadcast-{broadcast_id}-{uid}",
                fmt=fmt,
            )
        except Exception as exc:
            print(f"[broadcast] email to user {uid} failed: {exc}")


@app.route("/admin/notifications/broadcast", methods=["POST"])
@require_role("admin")
def admin_broadcast_notification():
    """Publish a site-wide notification: one in-app row per user, optionally
    with an email copy. Body is stored raw (plain or markdown) — every render
    path escapes/sanitizes.

    Idempotent on broadcast_id (client-generated, persisted across a manual
    retry — see publishBroadcast() in frontend/index.html): if the response to
    the first attempt was lost in transit and the admin retries, replaying the
    same broadcast_id returns the original result instead of re-inserting a
    notification for every user and re-sending every email.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400
    raw_title = data.get("title", "")
    raw_body = data.get("body", "")
    raw_format = data.get("format", "plain")
    raw_email = data.get("email", False)
    raw_broadcast_id = data.get("broadcast_id", "")
    if not isinstance(raw_title, str) or not isinstance(raw_body, str):
        return jsonify({"error": "title/body must be strings"}), 400
    if not isinstance(raw_format, str):
        return jsonify({"error": "format must be a string"}), 400
    if not isinstance(raw_email, bool):
        return jsonify({"error": "email must be a boolean"}), 400
    if not isinstance(raw_broadcast_id, str):
        return jsonify({"error": "broadcast_id must be a string"}), 400
    # Fall back to a fresh id for a caller that doesn't send one (no
    # idempotency protection in that case, but still a valid single publish).
    broadcast_id = raw_broadcast_id.strip()[:100] or uuid.uuid4().hex

    title = _sanitize_plain_text(raw_title, max_len=200)
    if not title:
        return jsonify({"error": "title required"}), 400
    # Keep the raw body (do NOT run _sanitize_plain_text — it would strip
    # markdown markup); just length-clamp. Client render paths handle safety.
    body = raw_body.strip()[:NOTIF_BROADCAST_BODY_MAX]
    if not body:
        return jsonify({"error": "body required"}), 400
    fmt = "markdown" if raw_format == "markdown" else "plain"
    do_email = raw_email

    user_ids = [u["id"] for u in list_users()]
    is_new, result = publish_broadcast_atomically(
        user_ids, broadcast_id, title, body, fmt, do_email,
    )
    if is_new and do_email and user_ids:
        threading.Thread(
            target=_broadcast_notification_emails,
            args=(broadcast_id, user_ids, title, body, fmt),
            daemon=True,
        ).start()
    response = {"ok": True, **result}
    if not is_new:
        response["replayed"] = True
    return jsonify(response)


# ─── AI Routes ─────────────────────────────────────────────

@app.route("/ai/config", methods=["GET", "PUT"])
@app.route("/ai/config/client", methods=["GET"])
@app.route("/ai/test-connection", methods=["POST"])
@app.route("/ai/chat", methods=["POST"])
@app.route("/ai/result/<int:article_id>", methods=["POST"])
@require_role("user", "admin")
def retired_personal_ai(article_id=None):
    return jsonify({"code": "PERSONAL_AI_REMOVED", "error": "个人 AI 与结果共享已移除，请使用服务端 AI 功能"}), 410


class _SystemAIService:
    """AIService for a server-side job, reporting into the system-AI health signal.

    Health has to be recorded per *provider call*, not per job iteration. A
    cached summary/translation, or an article that turned out to need nothing,
    finishes the iteration without touching the AI at all — counting that as
    "the AI works" cleared a real outage, and with the key suspended the admin
    got a 失败/恢复 pair every 30 seconds instead of one alert.

    Only the background jobs use this: every call it wraps runs on the server
    API, so a user's own key can never move this signal.
    """

    def __init__(self, job: str, **kwargs):
        object.__setattr__(self, "_job", job)
        object.__setattr__(self, "_svc", AIService(**kwargs))

    def __getattr__(self, name):
        attr = getattr(self._svc, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            try:
                result = attr(*args, **kwargs)
            except Exception as exc:
                _note_system_ai_failure(self._job, exc)
                raise
            _note_system_ai_success()
            return result

        return call

    def __setattr__(self, name, value):
        setattr(self._svc, name, value)


@track_generation("summary")
def _generate_article_summary(article_id: int, config: dict,
                              use_shared_cache: bool = True,
                              save_shared_cache: bool = True) -> tuple[str, bool]:
    """Generate and cache a single-article AI summary."""
    cached = _get_ai_result(article_id) if use_shared_cache else None
    if cached and cached.get("summary"):
        return cached["summary"], True

    article = _fetch_article_body(article_id)
    if not article:
        raise KeyError("article not found")

    svc = _SystemAIService(
        "自动摘要",
        api_key=config["api_key"],
        endpoint=config["endpoint"],
        model=config["model"],
        provider_type=config.get("provider_type", "openai"),
    )
    text = article.get("body_html") or article.get("summary") or ""
    title = article.get("title", "")
    if hasattr(getattr(svc, "_svc", svc), "summarize_with_signals"):
        svc.digest_categories = _digest_categories(_digest_category_definitions())
        summary, signals = svc.summarize_with_signals(article_text=text, title=title)
    else:
        summary, signals = svc.summarize(article_text=text, title=title), None
    if save_shared_cache:
        saved = _save_ai_result(
            article_id,
            summary=summary,
            summary_provider=config.get("provider") or config.get("provider_type"),
            summary_model=config.get("model"),
            summary_by_user_id=config.get("user_id"),
        )
        if not saved:
            raise RuntimeError("Could not save article AI summary")
        if signals:
            normalized = normalize_signals(article, signals)
            normalized["category_schema"] = _digest_category_schema(svc.digest_categories)
            _save_digest_signals(article_id, normalized)
    return summary, False


def _run_ai_connection_test(config: dict | None) -> tuple[dict, int]:
    """Test the administrator-managed system AI connection."""
    if not config or not config.get("api_key"):
        return {"error": "AI not configured. Save API config first."}, 400
    try:
        svc = AIService(
            api_key=config["api_key"],
            endpoint=config["endpoint"],
            model=config["model"],
            provider_type=config.get("provider_type", "openai"),
        )
        response = svc.test_connection()
        if not response or not response.strip():
            return {"error": "Connection test returned empty response"}, 502
        return {"ok": True, "response": response}, 200
    except requests.exceptions.ConnectTimeout as exc:
        _log_ai_failure("AI connection test timed out while connecting", exc, config["api_key"])
        return {"error": "连接 AI 服务超时。请检查 API 地址是否正确，或 Docker 容器是否配置了 HTTP_PROXY 环境变量"}, 502
    except requests.exceptions.ConnectionError as exc:
        _log_ai_failure("AI connection test could not connect", exc, config["api_key"])
        return {"error": "无法连接 AI 服务。请检查网络代理配置"}, 502
    except requests.exceptions.Timeout as exc:
        _log_ai_failure("AI connection test timed out", exc, config["api_key"])
        return {"error": "AI 服务响应超时"}, 502
    except Exception as exc:
        _log_ai_failure("AI connection test failed", exc, config["api_key"])
        return {"error": "AI connection test failed"}, 502


def _log_ai_failure(message: str, exc: Exception, api_key: str = "") -> None:
    """Log a compact provider failure without traceback URLs or credentials."""
    if isinstance(exc, requests.exceptions.RequestException):
        # requests exceptions may embed the complete request URL.  Arbitrary
        # query parameter names cannot be safely redacted, so retain only the
        # useful failure class and never stringify a network exception.
        detail = type(exc).__name__
    else:
        detail = _redact_api_error(str(exc), api_key)
    app.logger.error("%s: %s", message, detail or type(exc).__name__)


@app.route("/admin/system-ai-config/test", methods=["POST"])
@require_role("admin")
def admin_system_ai_test_connection():
    """Test the admin-configured system AI (drives background auto summary/translate)."""
    body, status = _run_ai_connection_test(get_system_ai_config())
    # A passing test is as good as a background call succeeding — clear the
    # streak (and send the recovery notice) without waiting for the next job.
    # A failing one is not counted: a manual probe shouldn't push the streak
    # toward an alert the admin is already looking at.
    if status == 200:
        _note_system_ai_success()
    return jsonify(body), status


def _resend_to_email(config) -> str:
    """The notification address out of a notification_config, in either shape it
    travels in: a dict (request payload) or the JSON string it is stored as."""
    if isinstance(config, str):
        try:
            config = json.loads(config or "{}")
        except (json.JSONDecodeError, TypeError):
            config = {}
    if not isinstance(config, dict):
        return ""
    resend = config.get("resend")
    if not isinstance(resend, dict):
        return ""
    return str(resend.get("to_email") or "").strip()


def _notification_recipient(user_id: int) -> str:
    """Best email to reach a user at: prefer the address they set for
    notifications, fall back to their account email."""
    try:
        settings = get_user_settings(user_id) or {}
        nc = settings.get("notification_config") or "{}"
        if isinstance(nc, str):
            try:
                nc = json.loads(nc)
            except (json.JSONDecodeError, TypeError):
                nc = {}
        to_email = ((nc.get("resend") or {}).get("to_email") or "").strip()
        if to_email:
            return to_email
    except Exception:
        pass
    user = get_user(user_id) or {}
    return (user.get("email") or "").strip()


def _send_notification_email(user_id: int, title: str, body: str,
                             idempotency_key: str | None = None,
                             fmt: str = "plain") -> bool:
    """Email a user a copy of an in-app notification. Best-effort; never
    raises. Markdown bodies use the notification email sanitizer; the default
    remains literal plain text so ordinary system notifications retain their
    existing rendering.

    idempotency_key, when given, is passed to Resend so a caller that retries
    after a lost response (see admin_broadcast_notification's broadcast_id
    dedup) can't cause the same email to actually go out twice, even if our
    own DB-level dedup were ever bypassed."""
    api_key = os.environ.get("RESEND_API_KEY", "")
    to_email = _notification_recipient(user_id)
    if not api_key:
        _note_email_delivery_failure("RESEND_API_KEY 未配置")
        return False
    if not to_email:
        return False
    from_email = os.environ.get("RAYNEWS_FROM_EMAIL") or ""

    try:
        html = email_templates.notification(title, render_notification_email_body(body, fmt))
        send_email(
            api_key,
            to_email,
            f"RayNews 通知 — {title}",
            html,
            from_name="RayNews",
            from_email=from_email,
            idempotency_key=idempotency_key,
        )
        _clear_email_delivery_failure_alert()
        return True
    except Exception as exc:
        _note_email_delivery_failure(str(exc))
        print(f"[notify] Failed to send notification email to user {user_id}: {exc}")
        return False


def _notify_user(user_id: int, ntype: str, title: str, body: str = "") -> bool:
    """Deliver a notification to a user on both channels: insert an in-app
    row (头像菜单 → 我的通知) and email a copy. Each leg is best-effort and
    independent, so a DB or mail hiccup never breaks the caller.

    Returns whether the durable in-app copy was written. Callers use that as
    the minimum delivery signal; email remains best-effort.
    """
    inapp_delivered = False
    try:
        add_notification(user_id, ntype, title, body)
        inapp_delivered = True
    except Exception as exc:
        print(f"[notify] Failed to add in-app notification for user {user_id}: {exc}")
    _send_notification_email(user_id, title, body)
    return inapp_delivered


def _notify_admins(ntype: str, title: str, body: str) -> int:
    """Send one notification to every admin, both channels. Returns how many
    admins were reached. Never raises: alerting is best-effort by definition —
    the caller is usually a background job that must keep running."""
    try:
        admins = [u for u in list_users() if u.get("role") == "admin"]
    except Exception as exc:
        print(f"[notify] admin lookup failed for {ntype}: {exc}")
        return 0
    notified = 0
    for admin in admins:
        try:
            if _notify_user(admin["id"], ntype, title, body):
                notified += 1
        except Exception as exc:
            print(f"[notify] {ntype} to admin {admin['id']} failed: {exc}")
    return notified


EMAIL_DELIVERY_FAILURE_ALERTED_STATE_KEY = "email_delivery_failure_alerted"
EMAIL_DELIVERY_FAILURE_TITLE = "邮件推送服务不可用"


def _note_email_delivery_failure(reason: str) -> None:
    safe_reason = str(reason or "邮件发送失败")
    configured_api_key = os.environ.get("RESEND_API_KEY", "")
    if configured_api_key:
        safe_reason = safe_reason.replace(
            configured_api_key, "[redacted credential]"
        )
    safe_reason = re.sub(
        r"""(?ix)
        ["']?\bRESEND_API_KEY\b["']?\s*[=:]\s*
        (?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)
        """,
        "[redacted credential]",
        safe_reason,
    )
    safe_reason = re.sub(
        r"""(?ix)["']?\bRESEND_API_KEY\b["']?""",
        "[redacted credential]",
        safe_reason,
    )
    safe_reason = re.sub(r"\s+", " ", safe_reason).strip()[:300]
    try:
        if not claim_app_state_flag(EMAIL_DELIVERY_FAILURE_ALERTED_STATE_KEY):
            return
    except Exception:
        pass

    delivered = 0
    try:
        admins = [user for user in list_users() if user.get("role") == "admin"]
    except Exception as exc:
        print(f"[notify] email delivery failure admin lookup failed: {exc}")
        admins = []

    for admin in admins:
        admin_id = admin.get("id")
        try:
            add_notification(
                admin_id, "email_delivery_failed", EMAIL_DELIVERY_FAILURE_TITLE,
                f"邮件推送服务不可用。原因：{safe_reason}\n\n"
                "请检查 RESEND_API_KEY、Resend 账户状态和 RAYNEWS_FROM_EMAIL 配置。",
            )
            delivered += 1
        except Exception as exc:
            print(
                "[notify] email delivery failure alert to admin "
                f"{admin_id} failed: {exc}"
            )

    if delivered == 0:
        _clear_email_delivery_failure_alert()


def _clear_email_delivery_failure_alert() -> None:
    try:
        set_app_state(EMAIL_DELIVERY_FAILURE_ALERTED_STATE_KEY, "0")
    except Exception as exc:
        print(f"[notify] email delivery failure alert clear failed: {exc}")


# ─── System AI health ──────────────────────────────────────
#
# Every background job (auto summary/translation/title/source classification)
# and the daily summary run on the one admin-configured system AI. Until now a
# dead key only showed up as log lines: the jobs kept retrying forever and the
# daily-summary alert was the single notification anyone got — and that one
# arrives at ~21:30, hours after the failures start. Track consecutive failures
# across all of them instead and tell the admins once the streak makes it clear
# the AI itself, not one article, is the problem.
# Three, not five: the evening daily-summary chain makes exactly four attempts
# (21:00 plus three retries), so a threshold of five could only ever be reached
# by the article jobs — which stay idle when there is nothing pending. At three
# the failure is reported around 21:20, ahead of the daily-summary alert, on a
# quiet day too.
SYSTEM_AI_FAILURE_ALERT_THRESHOLD = int(
    os.environ.get("SYSTEM_AI_FAILURE_ALERT_THRESHOLD", "3")
)
if "SYSTEM_AI_RECOVERY_SUCCESS_THRESHOLD" in os.environ:
    print(
        "[system-ai] SYSTEM_AI_RECOVERY_SUCCESS_THRESHOLD 已废弃并忽略；"
        "恢复现在由 SYSTEM_AI_RECOVERY_STABILITY_SECONDS 控制。"
    )
SYSTEM_AI_ALERT_COOLDOWN_SECONDS = max(
    0, int(os.environ.get("SYSTEM_AI_ALERT_COOLDOWN_SECONDS", "1800"))
)
SYSTEM_AI_RECOVERY_STABILITY_SECONDS = max(
    0.0, float(os.environ.get("SYSTEM_AI_RECOVERY_STABILITY_SECONDS", "3600"))
)
SYSTEM_AI_FAILURE_TITLE = "服务端 AI 调用连续失败，播客工作流已暂停"
SYSTEM_AI_RECOVERED_TITLE = "服务端 AI 已恢复，播客工作流恢复运行"

_system_ai_health = {
    "failures": 0,
    "alerted": False,
    "last_error": "",
    "jobs": [],
    "last_failure_at": 0.0,
    "last_success_at": 0.0,
    "failure_timestamp_dirty": False,
}
_system_ai_health_lock = threading.Lock()


# "Admins have already been told about this outage" is persisted, not just held
# in memory: the process restarts (deploys, watchdog, OOM) and an in-memory flag
# would let one ongoing outage re-alert on every restart. One outage, one alert —
# The incident state is persisted so restarts do not duplicate alerts.
SYSTEM_AI_ALERTED_STATE_KEY = "system_ai_failure_alerted"
SYSTEM_AI_ALERT_LAST_NOTIFIED_STATE_KEY = "system_ai_alert_last_notified_at"
SYSTEM_AI_LAST_FAILURE_STATE_KEY = "system_ai_last_failure_at"
SYSTEM_AI_LAST_SUCCESS_STATE_KEY = "system_ai_last_success_at"
SYSTEM_AI_LAST_FAILURE_MARKER_FILE = Path(DATA_DIR) / "system-ai-last-failure.marker"


@contextmanager
def _system_ai_failure_fence():
    """Serialize failure markers and stable completion across processes."""
    lock_path = Path(f"{SYSTEM_AI_LAST_FAILURE_MARKER_FILE}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_system_ai_failure_marker() -> float:
    path = Path(SYSTEM_AI_LAST_FAILURE_MARKER_FILE)
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return 0.0
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid system AI failure marker")
    return value


def _write_system_ai_failure_marker(epoch: float) -> None:
    value = float(epoch)
    if not math.isfinite(value) or value < 0:
        raise ValueError("invalid system AI failure marker")
    path = Path(SYSTEM_AI_LAST_FAILURE_MARKER_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as marker_file:
            marker_file.write(str(value))
            marker_file.flush()
            os.fsync(marker_file.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _clear_system_ai_failure_marker() -> None:
    path = Path(SYSTEM_AI_LAST_FAILURE_MARKER_FILE)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _system_ai_incident_is_active() -> bool:
    try:
        return get_app_state(SYSTEM_AI_ALERTED_STATE_KEY) in {"1", "2"}
    except Exception as exc:
        print(f"[system-ai] incident state read failed: {exc}")
        # A failed health-state read is not proof of recovery for a paused release.
        return True


def _system_ai_incident_is_notified() -> bool:
    """Whether admins have already received the current system-AI alert."""
    try:
        return get_app_state(SYSTEM_AI_ALERTED_STATE_KEY) == "1"
    except Exception as exc:
        # A failure here must leave the independent daily-summary alert intact.
        print(f"[daily-summary] system-AI state read failed: {exc}")
        return False


def _claim_system_ai_alert() -> str:
    """Atomically start a notified or cooldown-suppressed AI incident.

    The notification timestamp is persisted in the same ``BEGIN IMMEDIATE``
    transaction as the incident state, so a crash between claiming and recording
    the notification cannot leave ``last_notified`` at zero. ``claim_app_state_incident``
    in models.py does not accept a timestamp parameter and cannot be edited here,
    so the claim logic is mirrored in this transaction to set both keys together.
    """
    current = time.time()
    cooldown = max(0.0, float(SYSTEM_AI_ALERT_COOLDOWN_SECONDS))
    try:
        db = get_db()
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT value FROM app_state WHERE key = ?",
            (SYSTEM_AI_ALERTED_STATE_KEY,),
        ).fetchone()
        if row and row["value"] in {"1", "2"}:
            db.rollback()
            return "active"
        last_row = db.execute(
            "SELECT value FROM app_state WHERE key = ?",
            (SYSTEM_AI_ALERT_LAST_NOTIFIED_STATE_KEY,),
        ).fetchone()
        try:
            last_notified = float(last_row["value"]) if last_row else 0.0
        except (TypeError, ValueError):
            last_notified = 0.0
        in_cooldown = bool(last_notified) and current - last_notified < cooldown
        if in_cooldown:
            state, result = "2", "suppressed"
        else:
            state, result = "1", "notify"
        updated_at = datetime.now().isoformat(timespec="seconds")
        db.execute(
            "INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (SYSTEM_AI_ALERTED_STATE_KEY, state, updated_at),
        )
        if state == "1":
            db.execute(
                "INSERT INTO app_state (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (SYSTEM_AI_ALERT_LAST_NOTIFIED_STATE_KEY, str(current), updated_at),
            )
        db.commit()
        return result
    except Exception as exc:
        # A DB hiccup must not turn into a silent outage; alerting twice is the
        # safer failure mode than never alerting.
        print(f"[system-ai] alert claim failed: {exc}")
        return "notify"


def _release_system_ai_alert() -> None:
    """Release an alert claim that reached no administrator."""
    with _system_ai_health_lock:
        _system_ai_health["alerted"] = False
    try:
        # Reset the notification timestamp together with the incident state so a
        # released (undelivered) claim does not arm the cooldown and mute the
        # retry that _note_system_ai_failure owes the next failure.
        set_app_state_values(
            {
                SYSTEM_AI_ALERTED_STATE_KEY: "0",
                SYSTEM_AI_ALERT_LAST_NOTIFIED_STATE_KEY: "0",
            }
        )
    except Exception as exc:
        print(f"[system-ai] alert state release failed: {exc}")


def _record_system_ai_notification_time() -> None:
    try:
        set_app_state(SYSTEM_AI_ALERT_LAST_NOTIFIED_STATE_KEY, str(time.time()))
    except Exception as exc:
        print(f"[system-ai] notification timestamp write failed: {exc}")


def _reset_system_ai_health() -> None:
    """Forget the current streak — used when the admin saves a new system AI
    config, so a fresh key starts from zero (and can alert again if it is also
    broken, instead of being muted by the previous config's flag)."""
    with _system_ai_health_lock:
        # Raise the in-memory floor before any fallible I/O. If persisting the
        # reset fence fails, a later stable check still repairs from this floor.
        reset_now = time.time()
        reset_floor = max(
            float(_system_ai_health.get("last_failure_at") or 0.0), reset_now
        )
        _system_ai_health["last_failure_at"] = reset_floor
        _system_ai_health["failure_timestamp_dirty"] = True
        db_reset_committed = False
        marker_cleanup_failed = False
        try:
            with _system_ai_failure_fence():
                reset_floor = max(_read_system_ai_failure_marker(), reset_floor)
                _system_ai_health["last_failure_at"] = reset_floor
                _write_system_ai_failure_marker(reset_floor)
                set_app_state_values(
                    {
                        SYSTEM_AI_ALERTED_STATE_KEY: "0",
                        SYSTEM_AI_ALERT_LAST_NOTIFIED_STATE_KEY: "0",
                        SYSTEM_AI_LAST_FAILURE_STATE_KEY: "0",
                        SYSTEM_AI_LAST_SUCCESS_STATE_KEY: "0",
                    }
                )
                db_reset_committed = True
                try:
                    _clear_system_ai_failure_marker()
                except Exception as exc:
                    marker_cleanup_failed = True
                    print(f"[system-ai] alert marker cleanup failed: {exc}")
        except Exception as exc:
            print(f"[system-ai] alert state reset failed: {exc}")
        if not db_reset_committed:
            return

        # The four-key DB reset is already committed. Clear the old incident
        # counters even if sidecar cleanup failed, while retaining a conservative
        # floor/dirty bit until a later failure or stable reconciliation.
        _system_ai_health.update(
            {
                "failures": 0,
                "alerted": False,
                "last_error": "",
                "jobs": [],
                "last_failure_at": reset_floor if marker_cleanup_failed else 0.0,
                "last_success_at": 0.0,
                "failure_timestamp_dirty": marker_cleanup_failed,
            }
        )


def _note_system_ai_success() -> None:
    """Record a real provider success and end the current failure streak.

    Recovery notification is deliberately left to the periodic stability
    check: call volume must never substitute for a quiet recovery interval.
    """
    with _system_ai_health_lock:
        current = time.time()
        _system_ai_health["last_success_at"] = current
        try:
            # Routed through the same cross-process fence as the failure marker
            # so both timestamps are written under the shared lock. The health
            # lock is already held here, and every other fence user acquires it
            # first too — health-lock then fence is the consistent order.
            with _system_ai_failure_fence():
                set_app_state(SYSTEM_AI_LAST_SUCCESS_STATE_KEY, str(current))
        except Exception as exc:
            print(f"[system-ai] success timestamp write failed: {exc}")
        _system_ai_health.update(
            {
                "failures": 0,
                "last_error": "",
                "jobs": [],
            }
        )


def _redact_secrets(value, *known_secrets: str) -> str:
    secrets = [secret for secret in known_secrets if secret]
    try:
        system_config = get_system_ai_config() or {}
        if system_config.get("api_key"):
            secrets.append(system_config["api_key"])
    except Exception:
        pass
    return _redact_api_error(value, *secrets)


def _note_system_ai_failure(job: str, error) -> None:
    """Count one failed system-AI call. Alerts every admin exactly once per
    outage: the flag only clears after a real success and the stability window,
    so a provider that fails every 30 seconds cannot flap notifications."""
    reason = _redact_secrets(error).strip()[:300]
    with _system_ai_health_lock:
        current = time.time()
        _system_ai_health["last_failure_at"] = current
        marker_ok = db_ok = False
        try:
            with _system_ai_failure_fence():
                _write_system_ai_failure_marker(current)
                marker_ok = True
                set_app_state(SYSTEM_AI_LAST_FAILURE_STATE_KEY, str(current))
                db_ok = True
        except Exception as exc:
            print(f"[system-ai] failure timestamp write failed: {exc}")
        _system_ai_health["failure_timestamp_dirty"] = not (marker_ok and db_ok)
        _system_ai_health["failures"] += 1
        _system_ai_health["last_error"] = reason
        if job not in _system_ai_health["jobs"]:
            _system_ai_health["jobs"].append(job)
        if (
            _system_ai_health["failures"] < SYSTEM_AI_FAILURE_ALERT_THRESHOLD
            or _system_ai_health["alerted"]
        ):
            return
        _system_ai_health["alerted"] = True
        failures = _system_ai_health["failures"]
        jobs = list(_system_ai_health["jobs"])
    # The persisted claim is what actually guarantees one alert per outage: a
    # restart empties the counter above, and without this the same outage would
    # alert again three failures later.
    claim = _claim_system_ai_alert()
    if claim != "notify":
        return
    body = (
        f"服务端 AI 已连续 {failures} 次调用失败，受影响的后台任务："
        f"{'、'.join(jobs)}。\n\n"
        "播客工作流已暂停。暂停期间不再启动写稿、语音合成、上传或发布。"
        "已发布节目仍可收听。服务稳定恢复后，系统将自动重新生成受影响的未发布节目。\n\n"
        f"最近一次失败原因：{reason or '未知原因'}\n\n"
        "请到 管理员设置 → 服务端 API 检查 Endpoint、API Key、模型和余额，"
        "可用「测试连接」验证。恢复后系统会再发一条通知。"
    )
    print(f"[system-ai] {failures} consecutive failures ({', '.join(jobs)}): {reason}")
    if _notify_admins("system_ai_failed", SYSTEM_AI_FAILURE_TITLE, body) == 0:
        # A zero means no durable in-app notice was created. Release rather
        # than cooldown so a later provider failure can retry delivery; an
        # email-only failure remains deduplicated by its separate alert path.
        _release_system_ai_alert()
    # The notification timestamp was persisted atomically with the claim, so no
    # separate post-delivery write is needed (see _claim_system_ai_alert).


def _maybe_recover_stale_system_ai_incident() -> bool:
    """Close a quiet incident after one success and the stability window."""
    try:
        # Keep the in-memory state transition serialized with timestamp writes.
        # The transaction helper commits before returning, so every path takes
        # the health lock before touching SQLite and no lock-order inversion is
        # introduced.
        with _system_ai_health_lock:
            with _system_ai_failure_fence():
                marker_failure = _read_system_ai_failure_marker()
                effective_failure = max(
                    marker_failure,
                    float(_system_ai_health.get("last_failure_at") or 0.0)
                    if _system_ai_health["failure_timestamp_dirty"]
                    else 0.0,
                )
                if _system_ai_health["failure_timestamp_dirty"]:
                    _write_system_ai_failure_marker(effective_failure)
                if effective_failure > 0:
                    advance_app_state_epoch(
                        SYSTEM_AI_LAST_FAILURE_STATE_KEY, effective_failure
                    )
                _system_ai_health["failure_timestamp_dirty"] = False
                prior_state = complete_app_state_incident_if_stable(
                    SYSTEM_AI_ALERTED_STATE_KEY,
                    SYSTEM_AI_ALERT_LAST_NOTIFIED_STATE_KEY,
                    SYSTEM_AI_LAST_FAILURE_STATE_KEY,
                    SYSTEM_AI_LAST_SUCCESS_STATE_KEY,
                    SYSTEM_AI_RECOVERY_STABILITY_SECONDS,
                    now=time.time(),
                )
            # Always sync in-memory state to the durable verdict. When another
            # process already closed the incident (prior_state == "0") this
            # process would otherwise keep a stale alerted=True and mute the next
            # real outage; clearing failures/last_error/jobs matches the durable
            # truth whether this helper closed the incident or found it closed.
            _system_ai_health.update(
                {
                    "failures": 0,
                    "alerted": False,
                    "last_error": "",
                    "jobs": [],
                }
            )
            if prior_state not in {"1", "2"}:
                return False
    except Exception as exc:
        print(f"[system-ai] stable recovery failed: {exc}")
        return False

    if prior_state == "1":
        _notify_admins(
            "system_ai_recovered",
            SYSTEM_AI_RECOVERED_TITLE,
            "服务端 AI 调用已恢复正常，自动摘要、翻译、标题精简和每日总结等后台任务会继续运行。\n\n"
            "播客工作流已恢复。调度器将按原日期重新生成因本次故障暂停的节目，"
            "定时节目按原设置发布。已发布的节目不会重复发布。",
        )
    return True


@app.route("/ai/daily-summary", methods=["POST"])
@require_role("user", "admin")
def ai_daily_summary():
    """Reject the legacy per-reader generation route, including cached clients."""
    config = get_daily_summary_config()
    return jsonify({
        "error": (
            f"每日总结由服务器每天 {config['generate_at']}（{config['timezone']}）"
            "统一生成。管理员可在每日总结设置中重新生成"
        ),
        "status": "scheduled",
        "generate_at": config["generate_at"],
        "timezone": config["timezone"],
    }), 403


DIGEST_WEIGHT_ERROR = "请先前往「订阅源 → 分类模板」设置日报权重，启用分类的权重合计必须为 100%"


def _digest_weights(definitions):
    return {row["category"]: row["digest_weight"] for row in definitions
            if row.get("enabled", True) and not row.get("is_system") and row["category"] != UNCATEGORIZED}


def get_daily_summary_config():
    config = _stored_daily_summary_config()
    if config["enabled"] and os.path.exists(NEWS_DB):
        # Before the first fetch the category table may not exist yet. Older
        # installations get their percentages on the first category read.
        with _news_db_conn() as conn:
            if any(row[1] == "digest_weight" for row in conn.execute("PRAGMA table_info(source_category_definitions)")):
                total = conn.execute("SELECT SUM(digest_weight) FROM source_category_definitions "
                                     "WHERE enabled=1 AND is_system=0 AND category<>?", (UNCATEGORIZED,)).fetchone()[0]
                config["enabled"] = total == 100
    return config


@app.route("/admin/daily-summary-config", methods=["GET", "PUT"])
@require_role("admin")
def admin_daily_summary_config():
    ready = sum(_digest_weights(_digest_category_definitions()).values()) == 100
    try:
        if request.method == "PUT":
            data = request.get_json(silent=True)
            if isinstance(data, dict) and data.get("enabled") is True and not ready:
                raise ValueError(DIGEST_WEIGHT_ERROR)
            save_daily_summary_config(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    config = get_daily_summary_config()
    return jsonify({**config, "enabled": ready and config["enabled"], "weights_ready": ready,
                    "email_configured": bool(os.environ.get("RESEND_API_KEY", "").strip() and
                                             os.environ.get("RAYNEWS_FROM_EMAIL", "").strip())})


@app.route("/ai/daily-summary/today", methods=["GET"])
@require_role("user", "admin")
def ai_daily_summary_today():
    """The latest scheduled task's shared summary, including after midnight.

    Stored results and failures stay visible until the next local cutoff. With
    neither, report `generating` during the task's window (plus a little slack),
    `scheduled` while waiting for the next run, or `unavailable` after a missed
    generation window.
    """
    if not ai_permissions(g.user_id)["daily_digest"]:
        return _ai_denied()
    if not daily_enabled(g.user_id):
        return jsonify({"status": "disabled", "error": "请先启用每日总结"}), 403
    config = get_daily_summary_config()
    now = _daily_summary_now()
    task_date = _daily_summary_run_date(now, config)
    schedule = {"generate_at": config["generate_at"], "timezone": config["timezone"],
                "server_enabled": config["enabled"]}

    shared = _get_daily_summary_global_cache(task_date)
    if shared:
        return jsonify({
            "status": "completed",
            "date": task_date,
            **schedule,
            "summary": shared["summary"],
            "article_count": shared["article_count"],
            "stats": shared["stats"],
            "updated_at": shared["updated_at"],
        })

    if not config["enabled"]:
        return jsonify({"status": "server_disabled", "date": task_date, **schedule})

    # A day that has failed at least once reports differently to admins: they get
    # the reason and the retry control, everyone else gets the ordinary
    # "generating"/"unavailable" wording — a failing system AI key is an ops
    # detail, not something to show every reader.
    failure = _get_daily_summary_failure(task_date)
    if failure and int(failure.get("attempts") or 0) > 0:
        given_up = bool(int(failure.get("given_up") or 0))
        if getattr(g, "user_role", "") == "admin":
            return jsonify({
                "status": "failed" if given_up else "retrying",
                "date": task_date,
                **schedule,
                "error": failure.get("last_error") or "",
                "attempts": int(failure.get("attempts") or 0),
                "max_retries": DAILY_SUMMARY_MAX_RETRIES,
                "next_retry_at": failure.get("next_retry_at"),
                "retry_interval_minutes": DAILY_SUMMARY_RETRY_INTERVAL_SECONDS // 60,
                "can_retry": True,
            })
        return jsonify({
            "status": "unavailable" if given_up else "generating",
            "date": task_date,
            **schedule,
        })

    saved_window = _saved_daily_summary_window(task_date)
    cutoff = (saved_window[1] if saved_window else
              _daily_summary_cutoff(_dt.date.fromisoformat(task_date), config).timestamp())
    elapsed = (now.timestamp() - cutoff) / 60
    if elapsed < max(DAILY_SUMMARY_WINDOW_MINUTES, 1) + 5:
        # Inside (or just past) the scheduler's send window: a tick is either
        # running or about to. Slack on the tail so a slow AI call reads as
        # "still working" rather than flipping straight to unavailable.
        status = "generating"
    elif now.timestamp() < _daily_summary_cutoff(now.date(), config).timestamp():
        # With no saved result or failure from the last task, explain the next
        # scheduled run. Existing results/retries above stay visible until then.
        status = "scheduled"
    else:
        status = "unavailable"
    return jsonify({"status": status, "date": task_date, **schedule})


@app.route("/ai/daily-summary/retry", methods=["POST"])
@require_role("admin")
def ai_daily_summary_retry():
    """Admin-triggered retry of the latest scheduled task's failed generation.

    This route requires a failure record and restarts the automatic retry
    chain on failure. Manual regeneration is a separate, one-shot operation.
    """
    config = get_daily_summary_config()
    if not config["enabled"]:
        return jsonify({"status": "server_disabled", "error": "服务器已暂停每日总结，请先在管理员设置中开启"}), 409
    task_date = _daily_summary_run_date(_daily_summary_now(), config)
    failure = _get_daily_summary_failure(task_date)
    if not failure or int(failure.get("attempts") or 0) <= 0:
        return jsonify({
            "date": task_date,
            "error": "当前每日总结任务没有失败记录，无需重试",
            "status": "not_failed",
        }), 409

    _clear_daily_summary_failure(task_date)
    result = _broadcast_daily_summary(force=False, bypass_window=True, date_str=task_date)
    if result.get("reason") == "daily summary disabled":
        return jsonify({"status": "server_disabled", "date": task_date,
                        "error": "服务器已暂停每日总结"}), 409
    if result.get("status") == "error":
        state = _get_daily_summary_failure(task_date) or {}
        return jsonify({
            "date": task_date,
            "status": "failed" if int(state.get("given_up") or 0) else "retrying",
            "error": result.get("reason") or "",
            "attempts": int(state.get("attempts") or 0),
            "can_retry": True,
        }), 502
    if result.get("status") == "skipped" and result.get("reason") == "generation already running":
        return jsonify({"status": "retrying", "date": task_date,
                        "error": "", "message": "正在生成，请稍候"}), 202
    return jsonify({"status": "completed", "date": task_date, "message": "每日总结生成成功"})


def _beijing_now():
    """Explicit UTC+8 'now' — independent of the container's TZ env var
    (unlike SQLite's own datetime('now'), which is always UTC)."""
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8)))


def _daily_summary_now():
    return _dt.datetime.now(ZoneInfo(get_daily_summary_config()["timezone"]))


def _daily_summary_cutoff(day, config=None):
    config = config or get_daily_summary_config()
    hour, minute = map(int, config["generate_at"].split(":"))
    return _dt.datetime.combine(day, _dt.time(hour, minute), ZoneInfo(config["timezone"]))


def _daily_summary_run_date(now=None, config=None):
    """Latest due or already-started task; editing the clock cannot undo a run."""
    config = config or get_daily_summary_config()
    now = now or _daily_summary_now()
    now = now.astimezone(ZoneInfo(config["timezone"]))
    day = now.date()
    if now.timestamp() < _daily_summary_cutoff(day, config).timestamp():
        # The administrator may move today's cutoff after today's task started.
        # Keep that task visible and retryable, including across a restart. Old
        # installations have results/failures but no task-window records yet.
        started = False
        if os.path.exists(NEWS_DB):
            with _news_db_conn() as conn:
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                    "('daily_summary_tasks', 'daily_summary_global', 'daily_summary_failures')"
                )}
                for table in ("daily_summary_tasks", "daily_summary_global", "daily_summary_failures"):
                    if table in tables and conn.execute(
                            f"SELECT 1 FROM {table} WHERE date=?", (day.isoformat(),)).fetchone():
                        started = True
                        break
        if not started:
            day -= _dt.timedelta(days=1)
    return day.isoformat()


def _saved_daily_summary_window(date_str):
    if not os.path.exists(NEWS_DB):
        return None
    with _news_db_conn() as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('daily_summary_tasks', 'daily_summary_global')"
        )}
        if "daily_summary_tasks" in tables:
            row = conn.execute("SELECT window_start, window_end FROM daily_summary_tasks WHERE date=?",
                               (date_str,)).fetchone()
            if row:
                return tuple(row)
        # Completed digests from before task snapshots already saved their window.
        if "daily_summary_global" in tables:
            row = conn.execute("SELECT stats FROM daily_summary_global WHERE date=?", (date_str,)).fetchone()
            try:
                stats = json.loads(row[0]) if row else {}
                start, end = stats.get("window_start"), stats.get("window_end")
                if type(start) is int and type(end) is int and 0 < start < end:
                    return start, end
            except (TypeError, ValueError, AttributeError):
                pass
    return None


def _remember_daily_summary_task(date_str, config):
    """Persist the original window before the first AI call, including failures."""
    if not os.path.exists(NEWS_DB):
        return
    start, end = _digest_window(date_str, config)
    with _news_db_conn() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS daily_summary_tasks ("
                     "date TEXT PRIMARY KEY, window_start INTEGER NOT NULL, window_end INTEGER NOT NULL)")
        conn.execute("INSERT OR IGNORE INTO daily_summary_tasks(date,window_start,window_end) VALUES(?,?,?)",
                     (date_str, start, end))
        conn.commit()


def _digest_window(date_str: str, config=None) -> tuple[int, int]:
    """Local cutoffs, with continuity when the administrator changes the time."""
    saved = _saved_daily_summary_window(date_str)
    if saved:
        return saved
    day = _dt.date.fromisoformat(date_str)
    config = config or get_daily_summary_config()
    start = _daily_summary_cutoff(day - _dt.timedelta(days=1), config)
    cutoff = _daily_summary_cutoff(day, config)
    previous_date = (day - _dt.timedelta(days=1)).isoformat()
    previous_window = _saved_daily_summary_window(previous_date)
    previous_end = previous_window[1] if previous_window else None
    if previous_end is None and os.path.exists(NEWS_DB):
        try:
            # A window calculation must stay read-only: callers may already hold
            # a write transaction, and a first-use cache-table init would block it.
            with _news_db_conn() as conn:
                previous = conn.execute("SELECT stats FROM daily_summary_global WHERE date=?",
                                        (previous_date,)).fetchone()
            stats = json.loads(previous[0]) if previous else {}
            previous_end = stats.get("window_end") if isinstance(stats, dict) else None
        except (sqlite3.Error, TypeError, ValueError):
            pass  # No saved cutoff yet; use consecutive local scheduled times.
    if type(previous_end) is int and 0 < previous_end < cutoff.timestamp():
        return previous_end, int(cutoff.timestamp())
    return int(start.timestamp()), int(cutoff.timestamp())


def _digest_category_definitions() -> list[dict]:
    if not os.path.exists(NEWS_DB):
        return [{"category": key, "label": label, "digest_weight": 0} for key, label in CATEGORY_NAMES.items()]
    with _news_db_conn() as conn:
        conn.row_factory = sqlite3.Row
        return category_definitions(conn)


def _digest_categories(definitions):
    return {row["category"]: row["label"] for row in definitions
            if row["category"] != UNCATEGORIZED and not row.get("is_system") and row.get("enabled", True)}


def _digest_category_schema(categories):
    # A weight or sort change only affects selection. Label/key changes require reclassification.
    return hashlib.sha256(json.dumps(categories, sort_keys=True).encode()).hexdigest()


def _previous_digest_signals(date_str: str) -> list[dict]:
    if not os.path.exists(NEWS_DB):
        return []
    _init_daily_summary_global_table()
    with _news_db_conn() as conn:
        rows = conn.execute("""
            SELECT e.date, e.representative_article_id, e.event_json
            FROM daily_digest_events e
            JOIN (SELECT date FROM daily_summary_global WHERE date < ? ORDER BY date DESC LIMIT 7) d
            ON d.date = e.date WHERE e.selected = 1
            ORDER BY e.date DESC, e.representative_article_id
        """, (date_str,)).fetchall()
    result = []
    for day, article_id, encoded in rows:
        try:
            event = json.loads(encoded)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(event, dict) and event.get("event"):
            result.append({**event, "digest_date": day, "representative_article_id": article_id,
                           "event_id": event.get("event_id") or f"article-{article_id}"})
    return result


def _load_finalized_digest(date_str: str) -> dict | None:
    """Read one complete immutable generation from the same SQLite snapshot."""
    if not os.path.exists(NEWS_DB):
        return None
    with _news_db_conn() as conn:
        conn.execute("BEGIN")
        try:
            row = conn.execute("SELECT stats FROM daily_summary_global WHERE date = ?", (date_str,)).fetchone()
            stats = json.loads(row[0]) if row else {}
            snapshot = stats.get("snapshot")
            if not snapshot or snapshot.get("state") != "finalized":
                return None
            events = [json.loads(row[0]) for row in conn.execute(
                "SELECT event_json FROM daily_digest_events WHERE date = ? AND selected = 1", (date_str,)
            )]
            by_id = {event["event_id"]: event for event in events}
            if set(by_id) != set(snapshot["event_ids"]) or len(events) != len(snapshot["event_ids"]):
                return None
            return {**snapshot, "digest_date": date_str, "editorial_review": stats.get("editorial_review", []),
                    "events": [by_id[key] for key in snapshot["event_ids"]]}
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return None
            raise


def _digest_ai_service(job: str, config: dict):
    return _SystemAIService(job, api_key=config["api_key"], endpoint=config["endpoint"],
                            model=config["model"], provider_type=config.get("provider_type", "openai"))


def _review_digest_pairs(config: dict, pairs: list[dict], timeout: int):
    service = _digest_ai_service("日报去重", config)
    service.connect_timeout = min(5, timeout)
    service.request_timeout = timeout
    return service.compare_digest_pairs(pairs)


def _review_digest_edition(config: dict, events: list[dict], timeout: int):
    service = _digest_ai_service("日报成稿复核", config)
    service.connect_timeout = min(5, timeout)
    service.request_timeout = timeout
    return service.review_digest_selection(events)


@app.route("/admin/daily-digest/events", methods=["GET"])
@require_role("admin")
def admin_daily_digest_events():
    """Explain why each event entered or missed the saved digest."""
    date_str = request.args.get("date") or _daily_summary_run_date()
    try:
        _dt.date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"error": "invalid date"}), 400
    if not os.path.exists(NEWS_DB):
        return jsonify({"date": date_str, "events": []})
    if request.args.get("include_events") == "0":
        saved = _get_daily_summary_global_cache(date_str) or {}
        return jsonify({"date": date_str, "stats": saved.get("stats", {})})
    _init_daily_summary_global_table()
    with _news_db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT representative_article_id, event_json, score, reason, selected "
            "FROM daily_digest_events WHERE date = ? "
            "ORDER BY selected DESC, score DESC, representative_article_id", (date_str,)
        ).fetchall()
    saved = _get_daily_summary_global_cache(date_str) or {}
    return jsonify({"date": date_str, "stats": saved.get("stats", {}), "events": [
        {**dict(row), "event": json.loads(row["event_json"])} for row in rows
    ]})


def _init_daily_summary_global_table():
    if not os.path.exists(NEWS_DB):
        return
    try:
        with _news_db_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_summary_global (
                    date          TEXT PRIMARY KEY,
                    summary       TEXT NOT NULL,
                    article_count INTEGER NOT NULL DEFAULT 0,
                    stats         TEXT NOT NULL DEFAULT '{}',
                    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""CREATE TABLE IF NOT EXISTS daily_digest_events (
                date TEXT NOT NULL,
                representative_article_id INTEGER NOT NULL,
                event_json TEXT NOT NULL,
                score INTEGER NOT NULL,
                reason TEXT NOT NULL,
                selected INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(date, representative_article_id)
            )""")
            conn.commit()
    except Exception as e:
        print(f"[daily-summary] global cache table init failed: {e}")


def _get_daily_summary_global_cache(date_str: str) -> dict | None:
    if not os.path.exists(NEWS_DB):
        return None
    try:
        _init_daily_summary_global_table()
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT summary, article_count, stats, updated_at "
                "FROM daily_summary_global WHERE date = ?",
                (date_str,),
            ).fetchone()
        if not row:
            return None
        data = dict(row)
        try:
            data["stats"] = json.loads(data.get("stats") or "{}")
        except (json.JSONDecodeError, TypeError):
            data["stats"] = {}
        return data
    except Exception as e:
        print(f"[daily-summary] global cache read failed: {e}")
        return None


def _save_daily_summary_global_cache(date_str: str, summary: str,
                                     article_count: int, stats: dict,
                                     events: list[dict] | None = None) -> bool:
    if not os.path.exists(NEWS_DB):
        return False
    try:
        _init_daily_summary_global_table()
        with _news_db_conn() as conn:
            conn.execute(
                "INSERT INTO daily_summary_global "
                "(date, summary, article_count, stats, updated_at) "
                "VALUES (?, ?, ?, ?, datetime('now')) "
                "ON CONFLICT(date) DO UPDATE SET "
                "summary = excluded.summary, "
                "article_count = excluded.article_count, "
                "stats = excluded.stats, "
                "updated_at = datetime('now')",
                (date_str, summary, article_count, json.dumps(stats or {}, ensure_ascii=False)),
            )
            if (stats or {}).get("snapshot", {}).get("manual"):
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "daily_summary_sends" in tables:
                    conn.execute("DELETE FROM daily_summary_sends WHERE date=?", (date_str,))
                if "daily_summary_tasks" in tables:
                    conn.execute("UPDATE daily_summary_tasks SET window_end=? WHERE date=?",
                                 (stats["window_end"], date_str))
            if events is not None:
                conn.execute("DELETE FROM daily_digest_events WHERE date = ?", (date_str,))
                conn.executemany(
                    "INSERT INTO daily_digest_events "
                    "(date, representative_article_id, event_json, score, reason, selected) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [(date_str, group["representative"]["id"],
                      json.dumps(event_record(group), ensure_ascii=False), group["score"],
                      group["reason"], int(not group["reason"])) for group in events],
                )
            conn.commit()
        return True
    except Exception as e:
        print(f"[daily-summary] global cache write failed: {e}")
        return False


# Why the reason travels in a module global instead of the return value: the
# generator's contract (dict | None) is depended on by callers and tests, and the
# only consumer of the reason is _broadcast_daily_summary, which calls it
# synchronously on the same thread one line earlier. Generation is serialized by
# _daily_summary_generation_lock, so there is no second writer to race with.
_daily_summary_last_error = ""


def _set_daily_summary_error(reason: str) -> None:
    global _daily_summary_last_error
    # Provider errors can carry a whole response body; keep the stored/emailed
    # reason short enough to read at a glance.
    text = re.sub(r"\s+", " ", str(reason or "")).strip()
    _daily_summary_last_error = text[:400]


def _generate_daily_summary_global(date_str: str, *, regenerate: bool = False) -> dict | None:
    """Return (generating if needed) the one shared daily summary for date_str,
    using the admin-configured system AI. Returns None if it can't be produced
    yet (no system AI configured, or no articles for that date); the reason is
    left in _daily_summary_last_error for the caller to record and report."""
    _set_daily_summary_error("")
    cached = None if regenerate else _get_daily_summary_global_cache(date_str)
    if cached:
        return cached

    sys_config = get_system_ai_config()
    if not sys_config or not sys_config.get("enabled") or not sys_config.get("api_key"):
        print("[daily-summary] system AI not configured (管理员设置→服务端API), cannot generate")
        _set_daily_summary_error("系统 AI 未配置或未启用（管理员设置 → 服务端 API）")
        return None

    start, cutoff = _digest_window(date_str)
    if regenerate:
        # Carry the actual cutoff into tomorrow's window, including early editions.
        cutoff = int(_daily_summary_now().timestamp())
        articles = _fetch_articles_by_date(date_str, window=(start, cutoff))
    else:
        articles = _fetch_articles_by_date(date_str, include_ai_summary=True)
    if not articles:
        print(f"[daily-summary] no articles for {date_str}")
        _set_daily_summary_error(f"{date_str} 当日没有可用于生成摘要的文章")
        return None

    try:
        generation_started = time.monotonic()
        svc = _digest_ai_service("每日总结", sys_config)
        definitions = _digest_category_definitions()
        categories = _digest_categories(definitions)
        weights = _digest_weights(definitions)
        if sum(weights.values()) != 100:
            _set_daily_summary_error(DIGEST_WEIGHT_ERROR)
            return None
        quotas = digest_quotas(weights)
        svc.digest_categories = categories
        schema = _digest_category_schema(categories)
        missing = [article for article in articles if not article.get("digest_signals") or
                   article["digest_signals"].get("category_schema", schema) != schema]
        signal_failures = 0
        for offset in range(0, len(missing), 20):
            batch = missing[offset:offset + 20]
            try:
                generated = svc.batch_digest_signals(batch)
            except Exception as exc:
                if regenerate:
                    raise
                app.logger.warning("Daily signal batch failed: %s", _redact_api_error(str(exc)))
                generated = {}
            updates = []
            for article in batch:
                raw = generated.get(article["id"])
                article["digest_signal_fallback"] = raw is None
                if raw is None:
                    signal_failures += 1
                article["digest_signals"] = normalize_signals(article, raw)
                if raw is not None:
                    updates.append((article["id"], {**article["digest_signals"], "category_schema": schema}))
            _save_digest_signals_batch(updates)
        for article in articles:
            if article.get("digest_signals"):
                article["digest_signals"] = normalize_signals(article, article["digest_signals"])
            else:
                article["digest_signals"] = normalize_signals(article, None)
        # Normalized defaults can render a digest, but they do not establish
        # relative importance. Retry the run if a large share of AI signals is
        # missing; otherwise a few cached high scores can produce a 2-item
        # digest from hundreds of articles and get cached as today's result.
        if len(articles) >= 20 and signal_failures > max(5, len(articles) // 5):
            raise RuntimeError(
                f"event signal coverage too low: {len(articles) - signal_failures}/"
                f"{len(articles)} articles"
            )
        if signal_failures == len(articles):
            raise RuntimeError("AI event signal generation failed")
        groups = group_events(articles)
        candidates = rank_events(groups, [], cutoff=cutoff,
                                 max_events=SEMANTIC_CANDIDATE_LIMIT, min_events=SEMANTIC_CANDIDATE_LIMIT)
        groups, review = review_events(
            groups, candidates, _previous_digest_signals(date_str),
            lambda pairs, timeout: _review_digest_pairs(sys_config, pairs, timeout),
        )
        written = {}
        writing_failures = 0
        written_members = {}
        editorial = []

        def write_selection(selected):
            nonlocal writing_failures
            pending = []
            for position, group in enumerate(selected, 1):
                group["position"] = position
                key = group["representative"]["id"]
                members = {article["id"] for article in group["articles"]}
                if written_members.get(key) != members:
                    written_members[key] = members
                    written.pop(key, None)
                    pending.append(group)
            prepare_digest_copy(pending, definitions)
            for offset in range(0, len(pending), 10):
                try:
                    batch = pending[offset:offset + 10]
                    copy = svc.write_digest_events(batch)
                    if regenerate and not any(
                        isinstance(value, str) and value.strip()
                        for item in copy.values() for value in (item.get("headline"), item.get("sentence"))
                    ):
                        raise RuntimeError("AI 未返回有效的日报内容")
                    written.update(copy)
                except Exception as exc:
                    if regenerate:
                        raise
                    writing_failures += 1
                    app.logger.warning("Daily digest writing batch failed: %s", _redact_api_error(str(exc)))
            finish_digest_copy(pending, written)

        def select_edition(pool):
            return rank_events(pool, [], cutoff=cutoff, min_events=MAX_DIGEST_EVENTS,
                               edition_quotas=quotas)

        selected = select_edition(groups)
        write_selection(selected)
        # A single optional lead-story comparison precedes the two full
        # edition reviews. No extra request on ordinary, dispersed editions.
        for scope in ("focus", "edition", "followup"):
            if scope == "followup":
                # Recheck a changed edition. On an unchanged one, use this
                # last slot only for a newly isolated, uniquely matched story.
                scope = "edition" if editorial[-1]["merges"] else "excerpt"
                if scope == "excerpt" and not any(g["representative"].get("roundup_excerpt") for g in selected):
                    break
            groups, outcome = review_digest_selection(
                groups, selected, lambda events, timeout: _review_digest_edition(sys_config, events, timeout),
                scope=scope,
            )
            if regenerate and scope == "edition" and outcome["state"] == "failed":
                raise RuntimeError("AI 成稿复核失败，请检查服务端 API 后重试")
            if scope != "edition" and outcome["state"] == "skipped" and not outcome["refocused"]:
                continue
            editorial.append(outcome)
            if not outcome["merges"]:
                continue
            for group in selected:
                group.pop("position", None)
            selected = select_edition(groups)
            write_selection(selected)

        # A headline-only excerpt may still match a full report during review.
        # Once review is complete, release empty slots and refill only from
        # candidates with a usable fallback, without an unbounded writing loop.
        def publishable(selection):
            ready = []
            for group in selection:
                if group.get("no_chinese_copy"):
                    group["reason"] = "no usable summary"
                    group.pop("position", None)
                else:
                    group["position"] = len(ready) + 1
                    ready.append(group)
            return ready

        vacancies = {g["primary_category"] for g in selected if g.get("no_chinese_copy")}
        if vacancies:
            ready = publishable(selected)
            replacements = [g for g in groups if g["reason"] in ("daily category limit", "daily limit")
                            and g.get("primary_category") in vacancies
                            and any(source_summary(row) for row in g["articles"])]
            selected = select_edition(ready + replacements)
            write_selection(selected)
            selected = publishable(selected)
        if not selected:
            raise RuntimeError("当前参与日报的栏目没有可发布的新闻")
        summary = render_digest(selected, definitions, written)
        snapshot = {
            "version": SNAPSHOT_VERSION, "generation_id": uuid.uuid4().hex,
            "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(), "state": "finalized",
            "timezone": get_daily_summary_config()["timezone"], "window_start": start, "window_end": cutoff,
            "event_ids": [group["event_id"] for group in selected],
            "visible_event_ids": [group["event_id"] for group in selected],
            "category_quotas": quotas,
            "categories": {item["category"]: item["label"] for item in definitions},
        }
        if regenerate:
            snapshot["manual"] = True
        stats = {"total_articles": len(articles), "events": len(groups),
                 "articles_after_dedup": len(groups), "selected_events": len(selected),
                 "missing_signals": len(missing), "signal_fallbacks": signal_failures,
                 "writing_fallback_batches": writing_failures,
                 "semantic_merges": review["same_day_merges"],
                 "semantic_dedup_fallback": review["state"] == "rules_only",
                 "semantic_review_candidates": len(candidates) if len(candidates) > 1 else 0,
                 "event_selection_scope": "all_rule_grouped_events",
                 "semantic_review": review,
                 "editorial_review": editorial,
                 "rule_merges": len(articles) - len(groups) - review["same_day_merges"]
                 - sum(stage["merges"] for stage in editorial),
                 "cross_category_events": sum(len(g["category_candidates"]) > 1 for g in selected),
                 "ai_primary_categories": sum(g["category_source"] == "ai" for g in selected),
                 "primary_category_fallbacks": sum(bool(g.get("category_fallback")) for g in selected),
                 "elapsed_ms": round(1000 * (time.monotonic() - generation_started)),
                 "snapshot": snapshot,
                 "selected_articles_with_summary": sum(
                     bool(group["representative"].get("summary")) for group in selected
                 ),
                 "relative_ranked_events": sum(
                     group.get("selection_basis") == "relative ranking" for group in selected
                 ),
                 "window_start": start, "window_end": cutoff, "digest_item_count": len(selected)}
        if not _save_daily_summary_global_cache(date_str, summary, len(articles), stats, groups):
            raise RuntimeError("Could not persist daily digest and event audit")
        return {
            "summary": summary,
            "article_count": len(articles),
            "stats": stats,
        }
    except Exception as exc:
        reason = _redact_api_error(str(exc), sys_config["api_key"]) or "未知错误"
        app.logger.error("Daily summary generation failed: %s", reason)
        _set_daily_summary_error("AI 生成失败：" + reason)
        return None


_auto_summary_lock = threading.Lock()
_auto_translation_lock = threading.Lock()
_translation_repair_lock = threading.Lock()
_translation_repair_cursor: tuple[int, int] | None = None
_translation_repair_cursor_db_path: str | None = None
_auto_title_process_lock = threading.Lock()
_auto_source_classify_lock = threading.Lock()
_legacy_admin_source_settings_lock = threading.Lock()
_legacy_admin_source_settings_promoted = False


def _init_daily_summary_sends_table():
    if not os.path.exists(NEWS_DB):
        return
    try:
        with _news_db_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_summary_sends (
                    date       TEXT NOT NULL,
                    user_id    INTEGER NOT NULL,
                    email      TEXT NOT NULL,
                    status     TEXT NOT NULL DEFAULT 'sent',
                    sent_at    TEXT NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (date, user_id)
                )
            """)
            conn.commit()
    except Exception as e:
        print(f"[daily-summary] sends table init failed: {e}")


def _get_daily_summary_sent_user_ids(date_str: str) -> set[int]:
    """user_ids already *successfully* sent this date's summary — failed
    attempts are excluded on purpose so the next run retries them."""
    if not os.path.exists(NEWS_DB):
        return set()
    try:
        _init_daily_summary_sends_table()
        with _news_db_conn() as conn:
            rows = conn.execute(
                "SELECT user_id FROM daily_summary_sends WHERE date = ? AND status = 'sent'",
                (date_str,),
            ).fetchall()
        return {int(r[0]) for r in rows}
    except Exception as e:
        print(f"[daily-summary] sends read failed: {e}")
        return set()


def _record_daily_summary_send(date_str: str, user_id: int, email: str, status: str):
    if not os.path.exists(NEWS_DB):
        return
    try:
        _init_daily_summary_sends_table()
        with _news_db_conn() as conn:
            conn.execute(
                "INSERT INTO daily_summary_sends (date, user_id, email, status, sent_at) "
                "VALUES (?, ?, ?, ?, datetime('now')) "
                "ON CONFLICT(date, user_id) DO UPDATE SET "
                "email = excluded.email, status = excluded.status, sent_at = excluded.sent_at",
                (date_str, user_id, email, status),
            )
            conn.commit()
    except Exception as e:
        print(f"[daily-summary] sends write failed: {e}")


def _init_daily_summary_failures_table():
    if not os.path.exists(NEWS_DB):
        return
    try:
        with _news_db_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_summary_failures (
                    date            TEXT PRIMARY KEY,
                    attempts        INTEGER NOT NULL DEFAULT 0,
                    last_error      TEXT NOT NULL DEFAULT '',
                    last_attempt_at INTEGER NOT NULL DEFAULT 0,
                    next_retry_at   INTEGER,
                    given_up        INTEGER NOT NULL DEFAULT 0,
                    alerted         INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.commit()
    except Exception as e:
        print(f"[daily-summary] failures table init failed: {e}")


def _epoch_now() -> int:
    """Wall-clock seconds, isolated so retry scheduling can be driven in tests."""
    return int(time.time())


def _get_daily_summary_failure(date_str: str) -> dict | None:
    """This date's failure record, or None if the day has not failed (yet)."""
    if not os.path.exists(NEWS_DB):
        return None
    try:
        _init_daily_summary_failures_table()
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT date, attempts, last_error, last_attempt_at, next_retry_at, "
                "given_up, alerted FROM daily_summary_failures WHERE date = ?",
                (date_str,),
            ).fetchone()
        return dict(row) if row else None
    except Exception as e:
        print(f"[daily-summary] failure read failed: {e}")
        return None


def _record_daily_summary_failure(date_str: str, reason: str) -> dict:
    """Count one failed attempt for date_str and schedule (or stop) the retry.

    Attempt 1 is the scheduled run; each subsequent attempt is a retry
    DAILY_SUMMARY_RETRY_INTERVAL_SECONDS later. Once attempts exceed
    1 + DAILY_SUMMARY_MAX_RETRIES the day is given up on and next_retry_at is
    cleared, which is what makes the admin alert fire exactly once.

    Persisted rather than kept in memory so a restart mid-retry-chain neither
    restarts the count from zero (endless retrying) nor loses the failure state
    the ✨ panel reads to show the admin's retry button.
    """
    now = _epoch_now()
    state = {
        "date": date_str,
        "attempts": 1,
        "last_error": reason,
        "last_attempt_at": now,
        "next_retry_at": now + DAILY_SUMMARY_RETRY_INTERVAL_SECONDS,
        "given_up": 0,
        "alerted": 0,
    }
    if not os.path.exists(NEWS_DB):
        return state
    try:
        _init_daily_summary_failures_table()
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT attempts, alerted FROM daily_summary_failures WHERE date = ?",
                (date_str,),
            ).fetchone()
            attempts = int(row["attempts"]) + 1 if row else 1
            alerted = int(row["alerted"]) if row else 0
            delay = scheduled_ai_retry_delay(attempts)
            given_up = int(delay is None)
            next_retry_at = None if delay is None else now + delay
            conn.execute(
                "INSERT INTO daily_summary_failures "
                "(date, attempts, last_error, last_attempt_at, next_retry_at, given_up, alerted) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(date) DO UPDATE SET "
                "attempts = excluded.attempts, last_error = excluded.last_error, "
                "last_attempt_at = excluded.last_attempt_at, "
                "next_retry_at = excluded.next_retry_at, given_up = excluded.given_up",
                (date_str, attempts, reason, now, next_retry_at, given_up, alerted),
            )
            # Only the current day is ever consulted; keep a short tail for support
            # questions ("did last Tuesday fail?") and drop the rest.
            conn.execute("DELETE FROM daily_summary_failures WHERE date < ?",
                         ((_daily_summary_now() - timedelta(days=7)).strftime("%Y-%m-%d"),))
            conn.commit()
        state.update({
            "attempts": attempts,
            "next_retry_at": next_retry_at,
            "given_up": given_up,
            "alerted": alerted,
        })
    except Exception as e:
        print(f"[daily-summary] failure write failed: {e}")
    return state


def _clear_daily_summary_failure(date_str: str) -> None:
    """Drop the failure record — a later attempt succeeded, or an admin asked
    for a manual retry and the count should start over."""
    if not os.path.exists(NEWS_DB):
        return
    try:
        _init_daily_summary_failures_table()
        with _news_db_conn() as conn:
            conn.execute("DELETE FROM daily_summary_failures WHERE date = ?", (date_str,))
            conn.commit()
    except Exception as e:
        print(f"[daily-summary] failure clear failed: {e}")


def _claim_daily_summary_alert(date_str: str) -> bool:
    """Flip alerted 0→1 for this date, returning True only for the caller that
    won the flip. Guards against a second alert if two ticks (or a restart
    racing the tick that gave up) reach the notification step for one day."""
    if not os.path.exists(NEWS_DB):
        return True
    try:
        _init_daily_summary_failures_table()
        with _news_db_conn() as conn:
            cur = conn.execute(
                "UPDATE daily_summary_failures SET alerted = 1 "
                "WHERE date = ? AND alerted = 0",
                (date_str,),
            )
            conn.commit()
            claimed = cur.rowcount > 0
        return claimed
    except Exception as e:
        print(f"[daily-summary] alert claim failed: {e}")
        return False


def _release_daily_summary_alert(date_str: str) -> None:
    """Release a claim when no administrator received the in-app alert."""
    if not os.path.exists(NEWS_DB):
        return
    try:
        _init_daily_summary_failures_table()
        with _news_db_conn() as conn:
            conn.execute(
                "UPDATE daily_summary_failures SET alerted = 0 "
                "WHERE date = ? AND alerted = 1",
                (date_str,),
            )
            conn.commit()
    except Exception as e:
        print(f"[daily-summary] alert claim release failed: {e}")


def _daily_summary_retry_due(state: dict | None, now: int | None = None) -> bool:
    """True when an auto-retry for a failed day is owed right now."""
    if not state or int(state.get("given_up") or 0):
        return False
    next_retry_at = state.get("next_retry_at")
    if next_retry_at is None:
        return False
    return (now if now is not None else _epoch_now()) >= int(next_retry_at)


def _alert_admins_daily_summary_failure(date_str: str, state: dict) -> int:
    """Tell every admin the day's summary is not coming, and why.

    Both channels go through _notify_user, so the alert lands in 头像菜单 →
    我的通知 even when RESEND_API_KEY is unset or the mail send fails.
    """
    attempts = int(state.get("attempts") or 0)
    reason = state.get("last_error") or "未知原因"
    config = get_daily_summary_config()
    body = (
        f"{date_str} 的每日总结生成失败，已重试 {max(attempts - 1, 0)} 次仍未成功，"
        f"今日不再自动重试。\n\n"
        f"失败原因：{reason}\n\n"
        f"共尝试 {attempts} 次（首次为 {config['generate_at']}（{config['timezone']}）的定时生成，"
        f"之后每 {DAILY_SUMMARY_RETRY_INTERVAL_SECONDS // 60} 分钟重试一次）。\n\n"
        f"可在首页的每日总结面板点击「重试生成」手动再试一次。"
    )
    notified = _notify_admins("daily_summary_failed", DAILY_SUMMARY_FAILURE_TITLE, body)
    print(f"[daily-summary] {date_str} gave up after {attempts} attempt(s); "
          f"alerted {notified} admin(s): {reason}")
    return notified


DAILY_SUMMARY_NOTIFICATION_TITLE = "RayNews每日总结"
DAILY_SUMMARY_FAILURE_TITLE = "每日总结生成失败"


def _daily_summary_broadcast_id(date_str: str) -> str:
    """Claim key for one date's in-app fan-out (see publish_broadcast_atomically)."""
    return f"daily-summary-{date_str}"


def _deliver_daily_summary_inapp(date_str: str, result: dict) -> dict:
    """Drop the day's summary into every opted-in user's notification list.

    Delivery is idempotent on the date-derived broadcast id, which matters here:
    the scheduler ticks once a minute across a ten-minute window and a restart
    inside that window replays the same date. The claim row makes every tick
    after the first a no-op instead of a second copy in everyone's list.

    Independent of the email leg by design — a user with no email address
    configured, or a deployment with no RESEND_API_KEY at all, still gets the
    in-app copy.
    """
    config = get_daily_summary_config()
    if not config["enabled"] or config["delivery_method"] not in {"inapp", "both"}:
        return {"status": "skipped", "reason": "in-app delivery disabled", "recipients": 0}
    try:
        user_ids = get_daily_summary_inapp_user_ids()
        if not user_ids:
            return {"status": "skipped", "reason": "no in-app recipients", "recipients": 0}
        snapshot = result.get("stats", {}).get("snapshot", {})
        published, info = publish_broadcast_atomically(
            user_ids,
            _daily_summary_broadcast_id(date_str),
            DAILY_SUMMARY_NOTIFICATION_TITLE,
            result["summary"],
            # The summary is Markdown (with in-app article links); the client
            # renders it through the same escape → markdown → sanitize pipeline
            # it uses for translated article bodies.
            "markdown",
            email=False,
            ntype="daily_summary",
            daily_revision=snapshot.get("generation_id") if snapshot.get("manual") else None,
        )
        if not published:
            return {"status": "skipped", "reason": "already delivered today",
                    "recipients": int(info.get("recipients") or 0)}
        print(f"[scheduler] Daily summary in-app delivery for {date_str}: {len(user_ids)} recipient(s)")
        return {"status": "ok", "recipients": len(user_ids)}
    except Exception:
        # Never let the in-app leg take the email leg down with it.
        app.logger.exception("In-app daily summary delivery failed")
        return {"status": "error", "reason": "in-app delivery failed", "recipients": 0}


_daily_summary_generation_lock = threading.Lock()


def _broadcast_daily_summary(force: bool = False, bypass_window: bool = False, date_str=None, *, regenerate=False) -> dict:
    """Generate the one shared daily summary and deliver it on both channels.

    Regeneration bypasses the edition cache and publishes a new revision.
    Runs automatically at the configured local time; `force=True`
    (admin manual trigger) bypasses the time window and resends to every email
    subscriber regardless of history.

    Generation happens before either channel is consulted. It used to sit behind
    the RESEND_API_KEY and "any email subscribers?" checks, which was fine when
    email was the only channel — but the in-app copy goes to everyone by
    default, so a deployment with no mail configured must still produce and
    deliver the summary.

    Email send state is persisted in daily_summary_sends (date, user_id) rather
    than kept in memory: an in-memory "already sent today" set is lost on every
    restart, which could cause a duplicate broadcast if the process restarts
    inside the same day's send window. Persisting per-recipient status also
    lets a transient per-recipient failure (e.g. one bad email) get retried
    on the next scheduler tick instead of being silently skipped for the rest
    of the day. The in-app leg uses its own all-or-nothing claim row instead —
    it fans out in a single transaction, so it has no partial state to resume.
    """
    force = force or regenerate
    config = get_daily_summary_config()
    if not config["enabled"]:
        return {"status": "skipped", "reason": "daily summary disabled"}
    now = _daily_summary_now()
    today_str = date_str or (now.date().isoformat() if force else _daily_summary_run_date(now, config))

    if not force and not bypass_window:
        cutoff = _daily_summary_cutoff(_dt.date.fromisoformat(today_str), config)
        diff = (now.timestamp() - cutoff.timestamp()) / 60
        if diff < 0 or diff >= max(DAILY_SUMMARY_WINDOW_MINUTES, 1):
            return {"status": "skipped", "reason": "outside daily send window"}

    # A retry tick, an admin's manual retry and the scheduled run can all land on
    # the same minute; only one may hold an AI call for the day at a time.
    if not _daily_summary_generation_lock.acquire(blocking=False):
        return {"status": "skipped", "reason": "generation already running"}
    try:
        if not force:
            _remember_daily_summary_task(today_str, config)
        result = (_generate_daily_summary_global(today_str, regenerate=True) if regenerate
                  else _generate_daily_summary_global(today_str))
        if not result:
            reason = _daily_summary_last_error or "生成失败（请检查 管理员设置 → 服务端 API，或当日是否有文章）"
            if force:
                # An admin's ad-hoc resend (管理员设置 → 立即发送) is not the day's
                # scheduled run: a failed one reports back to the caller and stops
                # there. Letting it seed the retry record would start a half-hour
                # retry chain — and eventually a failure alert to every admin —
                # for what was a manual experiment at an arbitrary hour.
                return {"status": "error", "reason": reason}
            state = _record_daily_summary_failure(today_str, reason)
            if int(state.get("given_up") or 0):
                # Claim the daily alert FIRST: it is the atomic gate on news.db.
                # Checking the system-AI incident before claiming left a
                # read+claim TOCTOU across two DBs — a concurrent system-AI
                # claim between them sent both alerts to the same admins.
                if not _claim_daily_summary_alert(today_str):
                    pass  # another tick already owns today's daily alert
                elif _system_ai_incident_is_notified():
                    _release_daily_summary_alert(today_str)
                    print(
                        f"[daily-summary] {today_str} gave up after "
                        f"{int(state.get('attempts') or 0)} attempt(s); suppressed "
                        "because the system-AI incident is already notified"
                    )
                elif _alert_admins_daily_summary_failure(today_str, state) == 0:
                    _release_daily_summary_alert(today_str)
            return {"status": "error", "reason": reason,
                    "attempts": state.get("attempts"),
                    "given_up": bool(state.get("given_up"))}

        _clear_daily_summary_failure(today_str)
        config = get_daily_summary_config()
        inapp = (_deliver_daily_summary_inapp(today_str, result)
                 if config["enabled"] and config["delivery_method"] in {"inapp", "both"}
                 else {"status": "skipped", "reason": "in-app delivery disabled", "recipients": 0})
        email = (_deliver_daily_summary_email(today_str, result, force=force)
                 if config["enabled"] and config["delivery_method"] in {"email", "both"}
                 else {"status": "skipped", "reason": "email delivery disabled"})
        if regenerate:
            return {"status": "completed", "date": today_str, "inapp": inapp, "email": email}
        outcome = {**email, "inapp": inapp}
        if email["status"] == "skipped" and inapp["status"] == "ok":
            outcome["status"] = "ok"
            outcome.pop("reason", None)
        return outcome
    finally:
        _daily_summary_generation_lock.release()


def _deliver_daily_summary_email(date_str: str, result: dict, force: bool = False) -> dict:
    """Email the already-generated summary to every opted-in subscriber."""
    import json as _json
    from notifier import send_daily_summary_email

    config = get_daily_summary_config()
    if not config["enabled"] or config["delivery_method"] not in {"email", "both"}:
        return {"status": "skipped", "reason": "email delivery disabled"}
    today_str = date_str
    resend_api_key = os.environ.get("RESEND_API_KEY", "")
    if resend_api_key and not os.environ.get("RAYNEWS_FROM_EMAIL", "").strip():
        return {"status": "skipped", "reason": "RAYNEWS_FROM_EMAIL not set"}
    if not resend_api_key:
        print("[scheduler] RESEND_API_KEY not set, skipping")
        return {"status": "skipped", "reason": "RESEND_API_KEY not set"}

    try:
        db = get_db()
        rows = db.execute(
            "SELECT user_id, notification_config FROM user_settings WHERE daily_summary_enabled = 1"
        ).fetchall()
    except Exception:
        app.logger.exception("Daily summary recipient lookup failed")
        return {"status": "error", "reason": "recipient lookup failed"}

    recipients = {}  # user_id -> to_email
    for row in rows:
        settings = dict(row)
        if not daily_enabled(settings["user_id"]):
            continue
        nc = settings.get("notification_config", "{}")
        if isinstance(nc, str):
            try:
                nc = _json.loads(nc)
            except (_json.JSONDecodeError, TypeError):
                nc = {}
        to_email = _resend_to_email(nc)
        if to_email and is_valid_email(to_email):
            recipients[int(settings["user_id"])] = to_email

    print(f"[scheduler] Daily summary broadcast for {today_str}: {len(recipients)} subscriber(s)")
    if not recipients:
        return {"status": "skipped", "reason": "no subscribers"}

    already_sent = set() if force else _get_daily_summary_sent_user_ids(today_str)
    pending = {uid: email for uid, email in recipients.items() if uid not in already_sent}
    if not pending:
        return {"status": "skipped", "reason": "already sent today"}

    sent = 0
    for user_id, to_email in pending.items():
        config = _stored_daily_summary_config()
        if not config["enabled"] or config["delivery_method"] not in {"email", "both"}:
            break
        if not daily_enabled(user_id):
            continue
        try:
            snapshot = result["stats"].get("snapshot", {})
            revision = "-" + snapshot["generation_id"] if snapshot.get("manual") else ""
            # Idempotency key = one send per (date, user, edition). If a prior tick's send
            # actually reached Resend but its response never got back to us (so it
            # was recorded "failed" and retried this tick), Resend replays the
            # original instead of delivering a duplicate.
            send_daily_summary_email(
                resend_api_key, to_email, result["summary"], result["stats"],
                idempotency_key=f"daily-{today_str}-{user_id}{revision}",
            )
            _record_daily_summary_send(today_str, user_id, to_email, "sent")
            sent += 1
        except Exception as e:
            print(f"[scheduler] send to user {user_id} failed: {type(e).__name__}")
            _record_daily_summary_send(today_str, user_id, to_email, "failed")

    print(f"[scheduler] Daily summary broadcast for {today_str}: sent to {sent}/{len(pending)} pending "
          f"({len(recipients)} total subscriber(s))")
    return {"status": "ok", "sent": sent, "pending": len(pending), "subscribers": len(recipients), "date": today_str}


def _send_daily_summaries():
    """One scheduler tick: either the scheduled run, or a due retry.

    Retries have to live outside _broadcast_daily_summary's send window — the
    window is ten minutes wide while the retry chain runs for half an hour — so
    the decision of *whether* this tick may generate is made here, and the
    window check is bypassed once the day has a failure record.
    """
    config = get_daily_summary_config()
    if not config["enabled"]:
        return {"status": "skipped", "reason": "daily summary disabled"}
    today_str = _daily_summary_run_date(_daily_summary_now(), config)
    state = _get_daily_summary_failure(today_str)
    if state and int(state.get("attempts") or 0) > 0:
        if int(state.get("given_up") or 0):
            return {"status": "skipped", "reason": "gave up for today"}
        if not _daily_summary_retry_due(state):
            return {"status": "skipped", "reason": "waiting for next retry"}
        print(f"[scheduler] Daily summary retry #{int(state['attempts'])} for {today_str}")
        return _broadcast_daily_summary(force=False, bypass_window=True, date_str=today_str)
    return _broadcast_daily_summary(force=False, date_str=today_str)


def _daily_summary_loop():
    """Background loop: check every 60 seconds."""
    import time as _time
    _time.sleep(15)  # initial delay to let app start fully
    while True:
        try:
            _send_daily_summaries()
        except Exception as e:
            print(f"[scheduler] Error in loop: {e}")
        try:
            _maybe_recover_stale_system_ai_incident()
        except Exception as e:
            print(f"[scheduler] System AI stable recovery failed: {e}")
        try:
            prune_access_log()
        except Exception as e:
            print(f"[scheduler] Access log cleanup failed: {e}")
        _time.sleep(60)


def _system_auto_config(*flag_columns):
    flags = generation_settings()
    if not any(flags.get(key) for key in flag_columns):
        return None
    config = get_system_ai_config() or {}
    if not config.get("enabled") or not config.get("api_key"):
        _note_system_ai_failure("服务端 API 配置", "系统 AI 未配置或未启用")
        return None
    return {**config, **flags, "user_id": 0}



def _get_auto_summary_users() -> list[dict]:
    """Admin-enabled background article summarization, using the system AI config."""
    config = _system_auto_config("auto_summary_enabled")
    return [config] if config else []


def _get_auto_translation_users() -> list[dict]:
    """Admin-enabled background translation, using the system AI config."""
    config = _system_auto_config("auto_translate_title", "auto_translate_content")
    return [config] if config else []


def _has_latin(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]", text or ""))


def _plain_text(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html or "")
    return " ".join(text.split()).strip()


def _needs_translation(text: str) -> bool:
    text = _plain_text(text)
    if not text or not _has_latin(text):
        return False
    latin_count = len(re.findall(r"[A-Za-z]", text))
    cjk_count = len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", text))
    return cjk_count == 0 or (latin_count >= 40 and latin_count > cjk_count * 2)


def _title_weight(title: str) -> int:
    """Count Chinese-like characters as 2 and ASCII characters as 1."""
    return sum(1 if ord(ch) < 128 else 2 for ch in (title or "").strip())


TITLE_ERROR_BACKOFF_HOURS = float(os.environ.get("TITLE_ERROR_BACKOFF_HOURS", "6"))


def _within_error_backoff(error_at: str | None, hours: float = TITLE_ERROR_BACKOFF_HOURS) -> bool:
    """True if a recorded failure timestamp is recent enough that we should
    skip retrying for now. Shared by the title-translation and title-summary
    paths so a title that just failed isn't hammered every 10s at low temp.

    The stored timestamp comes from SQLite datetime('now'), which is UTC, so
    it's parsed with calendar.timegm (UTC), not time.mktime (local) — the
    latter silently skews the window by the host's UTC offset."""
    if not error_at:
        return False
    try:
        err_ts = calendar.timegm(time.strptime(error_at, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, TypeError):
        return False
    return (time.time() - err_ts) < hours * 3600


def _title_cjk_count(title: str) -> int:
    return len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]", title or ""))


def _title_total_chars(title: str) -> int:
    return len(re.sub(r"\s+", "", title or ""))


def _needs_title_summary(title: str) -> bool:
    return (
        _title_cjk_count(title) > TITLE_SUMMARY_TRIGGER_CJK
        or _title_total_chars(title) > TITLE_SUMMARY_TRIGGER_TOTAL
    )


def _strip_outer_title_quotes(text: str) -> str:
    pairs = (
        ("\"", "\""), ("'", "'"),
        (chr(0x201c), chr(0x201d)), (chr(0x2018), chr(0x2019)),
        (chr(0x300c), chr(0x300d)), (chr(0x300e), chr(0x300f)),
    )
    changed = True
    while changed and len(text) >= 2:
        changed = False
        for left, right in pairs:
            if text.startswith(left) and text.endswith(right):
                text = text[len(left):-len(right)].strip()
                changed = True
                break
    return text


def _remove_title_summary_prefix(text: str) -> str:
    prefixes = (
        "\u4ee5\u4e0b\u662f\u7b80\u5199\u540e\u7684\u6807\u9898",
        "\u4ee5\u4e0b\u662f\u538b\u7f29\u540e\u7684\u6807\u9898",
        "\u4ee5\u4e0b\u662f\u4f18\u5316\u540e\u7684\u6807\u9898",
        "\u6211\u4e3a\u4f60\u7b80\u5199\u540e\u7684\u6807\u9898",
        "\u6211\u4e3a\u4f60\u538b\u7f29\u540e\u7684\u6807\u9898",
        "\u6211\u4e3a\u4f60\u4f18\u5316\u540e\u7684\u6807\u9898",
        "\u7b80\u5199\u540e\u7684\u6807\u9898",
        "\u538b\u7f29\u540e\u7684\u6807\u9898",
        "\u4f18\u5316\u540e\u7684\u6807\u9898",
        "\u7b80\u5199\u6807\u9898",
        "\u77ed\u6807\u9898",
        "\u603b\u7ed3\u6807\u9898",
        "\u6807\u9898",
    )
    stripped = text.lstrip()
    for prefix in prefixes:
        if stripped.lower().startswith(prefix.lower()):
            rest = stripped[len(prefix):].lstrip()
            if rest.startswith((":", chr(0xff1a))):
                return rest[1:].lstrip()
    return text


def _normalize_cjk_quotes(text: str) -> str:
    """Convert ASCII straight quotes and Unicode curly quotes to Chinese corner brackets 「」 in CJK context."""
    # Paired double quotes — ASCII and Unicode curly
    text = re.sub(r'"([^"]+)"', r'「\1」', text)
    text = re.sub('\u201c([^\u201d]+)\u201d', r'「\1」', text)
    # Paired single quotes — ASCII and Unicode curly (only in CJK context)
    text = re.sub(
        r"'([^']+)'",
        lambda m: f'「{m.group(1)}」'
        if re.search(r'[\u4e00-\u9fff]', m.group(1))
        else m.group(0),
        text,
    )
    text = re.sub(
        '\u2018([^\u2019]+)\u2019',
        lambda m: f'「{m.group(1)}」'
        if re.search(r'[\u4e00-\u9fff]', m.group(1))
        else m.group(0),
        text,
    )
    return text


def _clean_title_summary(title: str | None) -> str:
    text = " ".join((title or "").strip().split())
    text = _remove_title_summary_prefix(text)
    text = re.sub(r"^\s*(?:[-*]\s+|\d{1,2}[.\u3001]\s+)", "", text)
    quote_chars = " \t\r\n" + "".join(chr(cp) for cp in (0x201c, 0x201d, 0x2018, 0x2019, 0x300c, 0x300d, 0x300e, 0x300f))
    # Only strip quote chars when both ends have them (prevent asymmetric tearing:
    # e.g. 飞行员「患有焦虑症」 should not become 飞行员「患有焦虑症)
    if text and text[0] in quote_chars and text[-1] in quote_chars:
        text = text.strip(quote_chars)
    text = _strip_outer_title_quotes(text).strip()
    text = _normalize_cjk_quotes(text)
    return text


_AI_REFUSAL_MARKERS = (
    "\u4ee5\u4e0b\u662f", "\u65e0\u6cd5", "\u4e0d\u80fd",
    "\u8bf7\u63d0\u4f9b", "\u8bf7\u8865\u5145", "as an ai", "i cannot", "i'm unable",
)


def _is_valid_title_summary(title: str | None) -> bool:
    text = _clean_title_summary(title)
    if not text:
        return False
    lowered = text.lower()
    bad_markers = _AI_REFUSAL_MARKERS + ("\u7b80\u5199\u540e\u7684",)
    if any(marker in lowered for marker in bad_markers):
        return False
    if chr(0x2026) in text or "..." in text:
        return False
    if text.startswith("{"):
        return False
    weight = _title_weight(text)
    return TITLE_SUMMARY_MIN_WEIGHT <= weight <= TITLE_SUMMARY_MAX_WEIGHT_HARD


def _parse_title_summary_result(raw: str | None) -> dict:
    text = (raw or "").strip()
    if not text:
        return {"title": "", "valid": False, "reason": "empty AI title summary"}
    match = re.search(r"\{.*\}", text, flags=re.S)
    if match:
        try:
            data = json.loads(match.group(0))
            return {
                "title": data.get("title") or "",
                "valid": bool(data.get("valid", True)),
                "reason": data.get("reason") or "",
            }
        except (json.JSONDecodeError, TypeError):
            pass
    return {"title": text, "valid": True, "reason": "legacy plain title summary"}


_TITLE_PUNCTUATION_PAIRS = (
    # ASCII/西文
    ("(", ")"), ("[", "]"), ("{", "}"),
    # 全角 / CJK
    ("\uff08", "\uff09"),   # （）
    ("\uff3b", "\uff3d"),   # ［］
    ("\uff5b", "\uff5d"),   # ｛｝
    # 中文专用
    ("\u300a", "\u300b"),   # 《》
    ("\u300c", "\u300d"),   # 「」
    ("\u300e", "\u300f"),   # 『』
    ("\u3010", "\u3011"),   # 【】
    ("\u3014", "\u3015"),   # 〔〕
    ("\u3016", "\u3017"),   # 〖〗
    ("\u3008", "\u3009"),   # 〈〉
    # 弯引号
    ("\u201c", "\u201d"),   # ""
    ("\u2018", "\u2019"),   # ''
)


def _strip_unbalanced_punctuation(title: str) -> str:
    """Drop orphaned members of paired punctuation \u2014 a \u300b with no opening
    \u300a, a dangling \u300c, etc. \u2014 so a title whose only defect is a stray
    bracket/quote is cleaned up in place instead of being shown (or clipped)
    with the orphan. Each pair type is matched independently with a depth
    counter: unmatched closers and leftover openers are removed."""
    remove: set[int] = set()
    for left, right in _TITLE_PUNCTUATION_PAIRS:
        if left == right:
            continue
        open_stack: list[int] = []
        for i, ch in enumerate(title):
            if ch == left:
                open_stack.append(i)
            elif ch == right:
                if open_stack:
                    open_stack.pop()
                else:
                    remove.add(i)
        remove.update(open_stack)
    if not remove:
        return title
    return "".join(ch for i, ch in enumerate(title) if i not in remove)


def _balanced_title_punctuation(title: str) -> bool:
    for left, right in _TITLE_PUNCTUATION_PAIRS:
        if title.count(left) != title.count(right):
            return False
        if title.find(right) != -1 and (title.find(left) == -1 or title.find(right) < title.find(left)):
            return False
    return True


def _looks_like_code_only_title(title: str) -> bool:
    compact = re.sub(r"[\s\-_.:\u3001\uff1a/]+", "", title or "")
    if not compact:
        return True
    if re.fullmatch(r"[\dA-Za-z]+", compact):
        digits = len(re.findall(r"\d", compact))
        letters = len(re.findall(r"[A-Za-z]", compact))
        return digits >= 3 or (digits > 0 and letters <= 4)
    if re.fullmatch(r"[\dA-Za-z.\-_/]+", title or ""):
        return True
    return False


# Attribution/sourcing words and wire-service names. These are excluded when
# checking whether a shortened title still carries the original's subject \u2014
# a title that only echoes "who reported it" (e.g. "\u636eFT\u62a5\u9053") without any of
# the actual subject/action tokens must not be treated as on-topic.
TITLE_ATTRIBUTION_STOPWORDS = {
    "\u62a5\u9053", "\u636e\u62a5\u9053", "\u636e\u6089", "\u6d88\u606f", "\u6d88\u606f\u4eba\u58eb", "\u63f4\u5f15", "\u77e5\u60c5\u4eba\u58eb", "\u62a5\u9053\u79f0", "\u62a5\u9053\u8bf4",
    "reuters", "bloomberg", "afp", "ap", "cnn", "bbc", "wsj", "ft",
    "\u8def\u900f", "\u5f6d\u535a", "\u7f8e\u8054\u793e", "\u6cd5\u65b0\u793e", "\u534e\u5c14\u8857\u65e5\u62a5", "\u91d1\u878d\u65f6\u62a5", "\u7ebd\u7ea6\u65f6\u62a5", "nyt",
    "sources", "reports", "reported", "reporting", "said", "according", "says",
}


def _title_keyword_tokens(title: str) -> set[str]:
    text = _clean_title_summary(title)
    cjk_tokens = set(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]{2,}", text))
    latin_tokens = {t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9.+#-]{1,}", text)}
    return cjk_tokens | latin_tokens


def _shares_title_signal(candidate: str, original_title: str) -> bool:
    original_tokens = _title_keyword_tokens(original_title) - TITLE_ATTRIBUTION_STOPWORDS
    if not original_tokens:
        return True
    candidate_tokens = _title_keyword_tokens(candidate) - TITLE_ATTRIBUTION_STOPWORDS
    if not candidate_tokens:
        return False
    if candidate_tokens & original_tokens:
        return True
    candidate_text = _clean_title_summary(candidate).lower()
    original_text = _clean_title_summary(original_title).lower()
    for token in original_tokens:
        if token.lower() in candidate_text:
            return True
    for token in candidate_tokens:
        if token.lower() in original_text:
            return True
    return False


def _validate_ai_title_summary_result(result: dict | str | None, original_title: str = "") -> dict:
    """Hard-reject only when the output structurally can't be a title summary
    at all (AI says so itself, or it doesn't fit the length/format contract
    the whole "shorten the title" feature exists to deliver). Everything else
    below (code-only text, unbalanced punctuation, missing keyword/number
    overlap with the original) is a probabilistic clue, not proof the result
    is wrong — a false positive on any one of them used to discard an
    otherwise-fine title forever, since the same input reliably re-triggers
    the same rule on every retry. Those are logged but kept instead: a
    slightly-off title beats no title. (_repair_title_summary, upstream,
    checks bracket/quote balance itself before picking a fallback clause, so
    a mid-bracket punctuation warning here should be rare in practice.)
    """
    data = _parse_title_summary_result(result) if isinstance(result, str) or result is None else dict(result)
    title = _repair_title_summary(data.get("title") or "")
    reason = data.get("reason") or ""
    if data.get("valid") is False:
        return {"title": title, "valid": False, "reason": reason or "AI marked title summary invalid"}
    if not _is_valid_title_summary(title):
        return {"title": title, "valid": False, "reason": "invalid title summary length or format"}
    warnings = []
    if _looks_like_code_only_title(title):
        warnings.append("code-only or numeric title")
    if not _balanced_title_punctuation(title):
        warnings.append("unbalanced punctuation")
    if original_title:
        # _shares_title_signal is a literal-keyword-overlap check that only
        # makes sense when both titles are in the same language (same-language
        # shortening). When the "summary" step is actually also translating
        # (original_title is still untranslated English), fall back to the
        # cross-language-safe numeric check instead — see _numbers_match.
        if _needs_translation(original_title):
            if not _numbers_match(original_title, title):
                warnings.append("missing numbers from original title")
        elif not _shares_title_signal(title, original_title):
            warnings.append("missing original title signal")
    if warnings:
        print(f"[auto-title] title summary kept despite soft warning(s) "
              f"({'; '.join(warnings)}): {title[:120]!r}")
    return {"title": title, "valid": True, "reason": reason}


def _title_numeric_values(text: str) -> set[float]:
    """Numbers in a title, including Chinese 万/亿-scaled numerals (e.g. "1万"
    -> 10000.0), normalized to their numeric value. Unlike words, a number's
    *value* should survive a correct translation even though its literal
    digits/formatting often don't (English "10,000" is routinely rendered as
    Chinese "1万"), so this is a safer cross-language sanity check than
    literal-token overlap (see _shares_title_signal).
    """
    text = text or ""
    values: set[float] = set()
    for m in re.finditer(r"\d[\d,]*\.?\d*", text):
        try:
            values.add(float(m.group(0).replace(",", "")))
        except ValueError:
            pass
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*([万亿])", text):
        try:
            values.add(float(m.group(1)) * (10000 if m.group(2) == "万" else 100000000))
        except ValueError:
            pass
    return values


def _numbers_match(original_title: str, candidate: str) -> bool:
    original_values = _title_numeric_values(original_title)
    if not original_values:
        return True
    return bool(original_values & _title_numeric_values(candidate))


def _validate_title_translation(translated: str | None, original_title: str) -> dict:
    """Sanity-check a translated title before it's saved as the site-wide title.

    Hard-rejects only truly unusable output: empty, an AI refusal/explanation
    instead of a translation, or an unparsed JSON payload — cases where
    there's no plausible title to fall back on at all. Everything else below
    (ellipsis/truncation look, code-only text, unbalanced punctuation, being
    shorter than expected, missing numbers from the original — see
    _numbers_match) is a probabilistic heuristic, not proof of a bad
    translation, and discarding on those used to permanently strand titles
    that legitimately tripped one rule or another on every retry (the same
    input reliably re-triggers the same rule, so it never self-heals). Those
    are logged as a warning but the translation is kept: a slightly-off
    translation is still more useful to readers than none at all.
    """
    title = _clean_title_summary(translated)
    if not title:
        return {"title": title, "valid": False, "reason": "empty translation"}
    if any(marker in title.lower() for marker in _AI_REFUSAL_MARKERS):
        return {"title": title, "valid": False, "reason": "AI refusal or explanation, not a translation"}
    if title.startswith("{"):
        return {"title": title, "valid": False, "reason": "unparsed JSON payload"}
    warnings = []
    if chr(0x2026) in title or "..." in title:
        warnings.append("looks truncated (ellipsis)")
    if _looks_like_code_only_title(title):
        warnings.append("code-only or numeric title")
    if not _balanced_title_punctuation(title):
        warnings.append("unbalanced punctuation")
    if _title_weight(title) < TITLE_SUMMARY_MIN_WEIGHT:
        warnings.append("shorter than expected")
    if not _numbers_match(original_title, title):
        warnings.append("missing numbers from original title")
    if warnings:
        print(f"[auto-title] translation kept despite soft warning(s) "
              f"({'; '.join(warnings)}): {title[:120]!r}")
    return {"title": title, "valid": True, "reason": ""}


def _clip_title_by_weight(title: str, max_weight: int = TITLE_SUMMARY_MAX_WEIGHT) -> str:
    title = _clean_title_summary(title)
    if _title_weight(title) <= max_weight:
        return title
    out = []
    weight = 0
    for ch in title:
        ch_weight = 1 if ord(ch) < 128 else 2
        if weight + ch_weight > max_weight:
            break
        out.append(ch)
        weight += ch_weight
    clipped = "".join(out).rstrip(" ，,、：:；;。.!！?？-_/")
    if " " in clipped and re.search(r"[A-Za-z0-9]$", clipped):
        clipped = clipped.rsplit(" ", 1)[0].rstrip(" ，,、：:；;。.!！?？-_/") or clipped
    return clipped


def _repair_title_summary(title: str | None) -> str:
    """Turn a slightly non-compliant AI title into a valid short title when safe.

    The sentence/clause splits below are punctuation-based and don't know
    about bracket/quote pairs — a naturally-written title can have a comma or
    colon nested inside a 「」/《》 quote (e.g. "「甲：从乙到丙」是丁"), and
    slicing there leaves one candidate with a dangling open bracket. Such a
    candidate can still be short enough to pass _is_valid_title_summary's
    length check, so it must also pass _balanced_title_punctuation before
    being accepted — otherwise a fragment like "「甲" gets picked as the
    "repaired" title instead of a genuinely complete clause.
    """
    text = _clean_title_summary(title)
    if not text:
        return ""
    text = text.replace("……", " ").replace("...", " ").replace("…", " ")
    text = " ".join(text.split())
    if _is_valid_title_summary(text) and _balanced_title_punctuation(text):
        return text

    # If the only defect is a dangling bracket/quote, drop the orphan(s) and
    # keep the full title rather than slicing off content — a stray 》 must
    # never survive into what the reader sees.
    if not _balanced_title_punctuation(text):
        stripped = _clean_title_summary(_strip_unbalanced_punctuation(text))
        if _is_valid_title_summary(stripped) and _balanced_title_punctuation(stripped):
            return stripped

    sentence_parts = [p.strip() for p in re.split(r"[。！？!?；;]\s*", text) if p.strip()]
    for part in sentence_parts:
        part = _clean_title_summary(part)
        if _is_valid_title_summary(part) and _balanced_title_punctuation(part):
            return part

    clause_source = sentence_parts[0] if sentence_parts else text
    clause_parts = [p.strip() for p in re.split(r"[，,、：:]\s*", clause_source) if p.strip()]
    for part in clause_parts:
        part = _clean_title_summary(part)
        if _is_valid_title_summary(part) and _balanced_title_punctuation(part):
            return part

    return _clip_title_by_weight(clause_source)


def _ensure_article_title_columns(conn) -> None:
    """Compatibility wrapper for shared, cross-process-safe title migration."""
    ensure_article_title_columns(conn)


def _invalidate_refresh_server_cache(article_id: int) -> None:
    """Best-effort: tell refresh_server.py to drop its in-memory cached
    /api/news/<id> response for this article, so the next read reflects the
    title/body update we just wrote to news.db instead of stale cached JSON.
    refresh_server is a separate process with no other way to learn about
    writes made here; without this, staleness only self-heals on the next
    ~15min fetcher cycle (which clears the whole cache) or when some client
    happens to poll /api/news/title-updates (which only handles title
    changes, not body_html).
    """
    try:
        requests.get(
            "http://127.0.0.1:8081/internal/cache-evict",
            params={"id": article_id},
            timeout=3,
        )
    except requests.exceptions.RequestException:
        pass  # non-fatal — cache will self-heal on the next fetcher cycle


def _save_title_result(article_id, kind, *, title=None, error=None, expected_title=None):
    """Commit one server variant and only that variant's success/error state."""
    if kind not in {"title_translation", "title_summary", "translated_title_summary"}:
        raise ValueError("invalid title result kind")
    if not _init_ai_results_table():
        return False
    with _news_db_conn() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='articles'").fetchone():
            _ensure_article_title_columns(conn)
        # Checking under the write lock fences both successful and failed AI
        # calls that finished after the fetcher replaced/deleted their source.
        conn.execute("BEGIN IMMEDIATE")
        if expected_title is not None:
            row = conn.execute("SELECT title,original_title,title_source FROM articles WHERE id=?", (article_id,)).fetchone()
            if not row or source_article_title(dict(row)) != expected_title:
                return False
        conn.execute("INSERT OR IGNORE INTO ai_results(article_id) VALUES(?)", (article_id,))
        if title is not None:
            conn.execute(
                f"UPDATE ai_results SET {kind}=?, {kind}_source='server', "
                f"{kind}_error=NULL, {kind}_error_at=NULL, updated_at=datetime('now') WHERE article_id=?",
                (_sanitize_plain_text(title, max_len=500), article_id),
            )
        elif error is not None:
            conn.execute(
                f"UPDATE ai_results SET {kind}_error=?, {kind}_error_at=datetime('now'), "
                "updated_at=datetime('now') WHERE article_id=?",
                (_redact_secrets(error)[:500], article_id),
            )
        else:
            raise ValueError("title or error required")
        conn.commit()
    return True


def _save_article_title_update(article_id, title, title_source="ai", *, expected_title=None):
    if not title:
        return False
    kind = "title_translation" if title_source == "translation" else "title_summary"
    return _save_title_result(article_id, kind, title=title, expected_title=expected_title)




def _article_age_days(article: dict) -> float:
    ts = article.get("timestamp")
    if ts is None:
        return 0.0
    try:
        return max(0.0, (time.time() - float(ts)) / 86400.0)
    except (TypeError, ValueError):
        return 0.0


def _translation_pending_fulltext(article: dict) -> bool:
    """Whether a Telegraph article still has only its Telegram excerpt.

    After the backfill window elapses, a still-excerpt-only article is allowed
    to translate its excerpt rather than waiting indefinitely for full text
    that may never arrive.
    """
    if not bool(article.get("telegraph_url")) or bool(article.get("has_full_content")):
        return False
    return _article_age_days(article) < RECENT_FULLTEXT_UPGRADE_DAYS


def _translation_looks_truncated(
    article: dict, cached_html: str, source_html: str
) -> bool:
    """Conservatively identify a cached translation made from an excerpt."""
    if not bool(article.get("has_full_content")) or not cached_html:
        return False
    source = _plain_text(source_html or "")
    translated = _plain_text(cached_html)
    if not (len(source) >= 400 and _has_latin(source)):
        return False
    if len(translated) < len(source) * 0.30:
        return True
    original = _plain_text(article.get("original_body_html") or "")
    return len(original) >= 400 and len(translated) < len(original) * 0.30


def _fetch_stale_translation_articles(
    limit: int = AUTO_TRANSLATION_BATCH_LIMIT,
) -> list[dict]:
    """Scan one historical keyset page for conservatively stale translations.

    ``limit`` bounds rows inspected, not stale rows returned. Advancing by the
    last inspected row ensures that full pages without candidates cannot pin
    every future scan to the newest history forever.
    """
    global _translation_repair_cursor, _translation_repair_cursor_db_path

    if limit <= 0:
        return []

    db_path = os.path.abspath(NEWS_DB)
    with _translation_repair_lock:
        if _translation_repair_cursor_db_path != db_path:
            _translation_repair_cursor = None
            _translation_repair_cursor_db_path = db_path
        if not os.path.exists(db_path):
            _translation_repair_cursor = None
            return []

        try:
            if not _init_ai_results_table():
                _translation_repair_cursor = None
                return []

            cursor = _translation_repair_cursor
            where_cursor = ""
            params: list = []
            if cursor is not None:
                cursor_timestamp, cursor_id = cursor
                where_cursor = (
                    "AND (a.timestamp < ? OR "
                    "(a.timestamp = ? AND a.id < ?)) "
                )
                params.extend((cursor_timestamp, cursor_timestamp, cursor_id))
            horizon_cutoff = time.time() - STALE_TRANSLATION_SCAN_HORIZON_DAYS * 86400
            repair_cutoff = time.time() - TRANSLATION_REPAIR_WINDOW_SECONDS
            params.extend((horizon_cutoff, repair_cutoff, limit))

            with _news_db_conn() as conn:
                ensure_article_source_columns(conn)
                rows = conn.execute(
                    "SELECT a.id, a.title, "
                    "       COALESCE(NULLIF(a.group_source, ''), a.source) AS source, "
                    "       a.origin_source, a.summary, a.body_html, a.timestamp, "
                    "       a.has_full_content, a.telegraph_url, "
                    "       a.original_body_html, r.translation, "
                    "       r.translation_updated_at "
                    "FROM articles a "
                    "JOIN ai_results r ON r.article_id = a.id "
                    "WHERE a.has_full_content = 1 "
                    "  AND r.translation IS NOT NULL "
                    "  AND TRIM(r.translation) <> '' "
                    f"{where_cursor}"
                    "  AND a.timestamp >= ? "
                    "  AND (r.translation_updated_at IS NULL "
                    "       OR r.translation_updated_at <= ?) "
                    "ORDER BY a.timestamp DESC, a.id DESC "
                    "LIMIT ?",
                    params,
                ).fetchall()
        except Exception as exc:
            print(f"[auto-translate] stale scan failed: {exc}")
            return []

        if rows and len(rows) == limit:
            last_row = rows[-1]
            _translation_repair_cursor = (
                int(last_row["timestamp"]),
                int(last_row["id"]),
            )
        else:
            _translation_repair_cursor = None

        selected = []
        for row in rows:
            article = dict(row)
            _, cached_html = _cached_full_translation(article.get("translation"))
            if not _translation_looks_truncated(
                article, cached_html, article.get("body_html") or ""
            ):
                continue
            article["translation_stale"] = True
            article["translate_content_needed"] = True
            article["translate_title_needed"] = _needs_translation(
                article.get("title", "")
            )
            selected.append(article)
        return selected


def _fetch_untranslated_articles(config: dict, limit: int = AUTO_TRANSLATION_BATCH_LIMIT) -> list[dict]:
    """Fetch recent today articles that need background title/body translation."""
    import datetime as _dt
    import sqlite3
    if not os.path.exists(NEWS_DB):
        return []
    translate_title = bool(config.get("auto_translate_title"))
    translate_content = bool(config.get("auto_translate_content"))
    if not translate_title and not translate_content:
        return []
    try:
        _init_ai_results_table()
        today_str = _dt.datetime.now().strftime("%Y-%m-%d")
        upgrade_cutoff = time.time() - RECENT_FULLTEXT_UPGRADE_DAYS * 86400
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            ensure_article_source_columns(conn)
            rows = conn.execute(
                "SELECT a.id, a.title, COALESCE(NULLIF(a.group_source, ''), a.source) AS source, "
                "       a.origin_source, a.summary, a.body_html, a.has_full_content, "
                "       a.telegraph_url, r.translation, r.title_translation "
                "FROM articles a "
                "LEFT JOIN ai_results r ON r.article_id = a.id "
                "WHERE a.date = ? "
                # Newest-first, and scan far more than one batch: the untranslated
                # rows are filtered in Python (the latin/CJK heuristic can't run in
                # SQL), so a tight oldest-first LIMIT would only ever see the oldest
                # articles of the day. Once the day exceeds that window, freshly
                # fetched English articles would never enter the candidate set and
                # stay untranslated forever. Mirrors the title-process scan.
                "ORDER BY a.timestamp DESC LIMIT ?",
                (today_str, max(limit * 8, AUTO_TRANSLATION_SCAN_LIMIT)),
            ).fetchall()
            # P2.9: also catch articles upgraded to full content after their
            # ``date`` left the today window (backfill succeeded on day >= 2).
            upgraded_rows = conn.execute(
                "SELECT a.id, a.title, COALESCE(NULLIF(a.group_source, ''), a.source) AS source, "
                "       a.origin_source, a.summary, a.body_html, a.has_full_content, "
                "       a.telegraph_url, r.translation, r.title_translation "
                "FROM articles a "
                "LEFT JOIN ai_results r ON r.article_id = a.id "
                "WHERE a.has_full_content = 1 "
                "  AND (r.translation IS NULL OR TRIM(r.translation) = '') "
                "  AND a.timestamp >= ? "
                "ORDER BY a.timestamp DESC LIMIT ?",
                (upgrade_cutoff, max(limit * 4, AUTO_TRANSLATION_SCAN_LIMIT // 2)),
            ).fetchall()
    except Exception as e:
        print(f"[auto-translate] fetch failed: {e}")
        return []

    selected = []
    seen_ids = set()
    for row in rows:
        article = dict(row)
        _, cached_html = _cached_full_translation(article.get("translation"))
        title_needed = translate_title and _needs_translation(article.get("title", "")) and not article.get("title_translation")
        content_needed = (
            translate_content
            and bool(article.get("body_html"))
            and not cached_html
            and not _translation_pending_fulltext(article)
            and _needs_translation(article.get("body_html") or article.get("summary") or "")
        )
        if title_needed or content_needed:
            article["translate_title_needed"] = title_needed
            article["translate_content_needed"] = content_needed
            selected.append(article)
            seen_ids.add(article["id"])
        if len(selected) >= limit:
            break
    # P2.9: backfill-upgraded articles that lost their "today" date.
    if len(selected) < limit:
        for row in upgraded_rows:
            article = dict(row)
            if article["id"] in seen_ids:
                continue
            _, cached_html = _cached_full_translation(article.get("translation"))
            if cached_html:
                continue
            title_needed = translate_title and _needs_translation(article.get("title", "")) and not article.get("title_translation")
            content_needed = (
                translate_content
                and bool(article.get("body_html"))
                and not _translation_pending_fulltext(article)
                and _needs_translation(article.get("body_html") or article.get("summary") or "")
            )
            if title_needed or content_needed:
                article["translate_title_needed"] = title_needed
                article["translate_content_needed"] = content_needed
                selected.append(article)
                seen_ids.add(article["id"])
                if len(selected) >= limit:
                    break
    return selected


def _save_article_translation(article_id: int, title: str | None = None,
                              body_html: str | None = None, *, expected_title=None) -> bool:
    """Persist only title metadata; translated bodies live in ai_results.

    ``body_html`` remains accepted for compatibility with callers/tests but is
    deliberately never written to the canonical unauthenticated article row.
    """
    if not os.path.exists(NEWS_DB):
        return False
    return bool(title and _save_article_title_update(article_id, title, "translation", expected_title=expected_title))


def _cached_full_translation(translation: str | None) -> tuple[str, str]:
    text = (translation or "").strip()
    if not text:
        return "", ""
    if text.startswith("{"):
        try:
            data = json.loads(text)
            return data.get("title", "") or "", data.get("html", "") or ""
        except (json.JSONDecodeError, TypeError):
            return "", ""
    if text.startswith("<"):
        return "", text
    return "", ""


@track_generation("translation")
def _translate_article_background(article: dict, config: dict) -> bool:
    svc = _SystemAIService(
        "自动翻译",
        api_key=config["api_key"],
        endpoint=config["endpoint"],
        model=config["model"],
        provider_type=config.get("provider_type", "openai"),
    )
    article_id = article["id"]
    translated_title = None
    translated_html = None
    cached_title = ""
    translation_cache_data = None

    if article.get("translate_content_needed"):
        cached_title, cached_html = _cached_full_translation(article.get("translation"))
        if cached_html and not article.get("translation_stale"):
            translated_html = cached_html
            # A cached body can outlive a source-title edit. Its embedded title
            # has no provenance and must not repopulate the invalidated title.
        else:
            title_for_translation = article.get("title", "") if article.get("translate_title_needed") else ""
            result = svc.translate_full(
                article.get("body_html") or "",
                "zh-CN",
                title=title_for_translation,
            )
            translated_html = result.get("html") or ""
            if article.get("translate_title_needed"):
                translated_title = result.get("title") or None
        if translated_html:
            translation_cache_data = json.dumps({
                "title": translated_title if translated_title is not None else cached_title,
                "html": translated_html,
            }, ensure_ascii=False)
        if article.get("translate_title_needed") and not translated_title:
            translated_title = svc.translate_title(article.get("title", ""), "zh-CN")

    elif article.get("translate_title_needed"):
        translated_title = svc.translate_title(article.get("title", ""), "zh-CN")

    _save_article_translation(article_id, title=translated_title, expected_title=source_article_title(article))
    # Publish only after the authenticated shared cache commit. The canonical
    # detail body remains original and is safe for unauthenticated readers.
    if translation_cache_data is not None:
        _save_ai_result(
            article_id,
            translation=translation_cache_data,
            translation_provider=config.get("provider") or config.get("provider_type"),
            translation_model=config.get("model"),
            translation_by_user_id=config.get("user_id"),
        )
        _publish_translation_update(article_id)
    return bool(translated_title or translated_html)


def _run_auto_translation_once():
    """Translate article titles/bodies in small batches for opted-in users."""
    if not _auto_translation_lock.acquire(blocking=False):
        return
    try:
        users = _get_auto_translation_users()
        if not users:
            return
        for config in users:
            today = _fetch_untranslated_articles(config, AUTO_TRANSLATION_BATCH_LIMIT)
            articles = []
            seen_ids = set()
            articles_by_id = {}
            for article in today:
                if article["id"] in seen_ids:
                    continue
                seen_ids.add(article["id"])
                articles_by_id[article["id"]] = article
                articles.append(article)
                if len(articles) >= AUTO_TRANSLATION_BATCH_LIMIT:
                    break

            remaining = AUTO_TRANSLATION_BATCH_LIMIT - len(articles)
            if remaining and config.get("auto_translate_content"):
                try:
                    historical = _fetch_stale_translation_articles(remaining)
                except Exception as exc:
                    print(f"[auto-translate] stale scan failed: {exc}")
                    historical = []
                for article in historical:
                    article = dict(article)
                    article["translate_title_needed"] = bool(
                        config.get("auto_translate_title")
                        and article.get("translate_title_needed")
                    )
                    if article["id"] in seen_ids:
                        existing = articles_by_id[article["id"]]
                        title_needed = bool(
                            config.get("auto_translate_title")
                            and (
                                existing.get("translate_title_needed")
                                or article.get("translate_title_needed")
                            )
                        )
                        content_needed = bool(
                            existing.get("translate_content_needed")
                            or article.get("translate_content_needed")
                        )
                        translation_stale = bool(
                            existing.get("translation_stale")
                            or article.get("translation_stale")
                        )
                        for key, value in article.items():
                            existing.setdefault(key, value)
                        existing["translate_title_needed"] = title_needed
                        existing["translate_content_needed"] = content_needed
                        if translation_stale:
                            existing["translation_stale"] = True
                        continue
                    seen_ids.add(article["id"])
                    articles_by_id[article["id"]] = article
                    articles.append(article)
                    if len(articles) >= AUTO_TRANSLATION_BATCH_LIMIT:
                        break
            if not articles:
                continue
            print(f"[auto-translate] User {config['user_id']}: translating {len(articles)} article(s)")
            for article in articles:
                try:
                    if _translate_article_background(article, config):
                        print(f"[auto-translate] Translated article {article['id']}: {article.get('title', '')[:50]}")
                except Exception as e:
                    print(f"[auto-translate] Article {article.get('id')}: failed: {e}")
    finally:
        _auto_translation_lock.release()


def _auto_translation_loop():
    """Background loop for opt-in automatic title/content translation."""
    import time as _time
    _time.sleep(60)
    while True:
        try:
            _run_auto_translation_once()
        except Exception as e:
            print(f"[auto-translate] Error in loop: {e}")
        _time.sleep(AUTO_TRANSLATION_INTERVAL_SECONDS)


def _get_auto_title_process_users() -> list[dict]:
    """Admin-enabled title translation/shortening, using the system AI config."""
    config = _system_auto_config("auto_translate_title", "auto_title_summary_enabled")
    return [config] if config else []


def _pending_title_tasks(title, cached, config):
    """Each variant has its own prerequisites, length check and retry clock."""
    translated = cached.get("title_translation") or ""
    needs = {
        "title_translation": bool(config.get("auto_translate_title") and _needs_translation(title)),
        "title_summary": bool(config.get("auto_title_summary_enabled") and _needs_title_summary(title)),
        "translated_title_summary": bool(
            config.get("auto_translate_title") and config.get("auto_title_summary_enabled")
            and translated and _needs_title_summary(translated)
        ),
    }
    return {
        kind: needed and not cached.get(kind)
        and not _within_error_backoff(cached.get(kind + "_error_at"))
        for kind, needed in needs.items()
    }


def _fetch_title_process_articles(config, limit=AUTO_TITLE_PROCESS_BATCH_LIMIT):
    if not _init_ai_results_table():
        return []
    with _news_db_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT a.* FROM articles a WHERE a.date=? ORDER BY a.timestamp DESC LIMIT ?",
            (datetime.now().strftime("%Y-%m-%d"), AUTO_TITLE_PROCESS_SCAN_LIMIT),
        ).fetchall()
    selected = []
    for row in rows:
        article = dict(row)
        cached = _get_ai_result(article["id"]) or {}
        title = source_article_title(article)
        if any(_pending_title_tasks(title, cached, config).values()):
            selected.append(article)
        if len(selected) >= limit:
            break
    return selected




def _title_service(config: dict) -> "_SystemAIService":
    return _SystemAIService(
        "标题精简",
        api_key=config["api_key"],
        endpoint=config["endpoint"],
        model=config["model"],
        provider_type=config.get("provider_type", "openai"),
    )


# On a rejected result we re-ask once with the failure reason as feedback and
# a higher temperature — a low-temp model tends to re-emit the same bad output
# verbatim, so a plain retry is wasted. One corrective retry is enough; beyond
# that the article backs off (error timestamp) instead of hammering every 10s.
TITLE_RETRY_TEMPERATURE = float(os.environ.get("TITLE_RETRY_TEMPERATURE", "0.5"))


def _translate_title_with_retry(svc: "AIService", title: str) -> dict:
    """Translate `title`, and if validation rejects the output, re-ask once
    with the failure reason as feedback. Returns the _validate_title_translation
    dict of whichever attempt succeeded, else the last failure."""
    raw = svc.translate_title(title, "zh-CN")
    result = _validate_title_translation(raw, title)
    if result["valid"]:
        return result
    raw2 = svc.translate_title(
        title, "zh-CN",
        feedback=result.get("reason") or "输出不合规",
        temperature=TITLE_RETRY_TEMPERATURE,
    )
    return _validate_title_translation(raw2, title)


def _summarize_title_with_retry(svc: "AIService", title: str) -> dict:
    """Shorten `title`, re-asking once with feedback if the first result is
    rejected. Returns the _validate_ai_title_summary_result dict."""
    raw = svc.summarize_title(title, TITLE_SUMMARY_MAX_CHARS, TITLE_SUMMARY_PROMPT_MIN_CHARS)
    result = _validate_ai_title_summary_result(_parse_title_summary_result(raw), original_title=title)
    if result["valid"]:
        return result
    raw2 = svc.summarize_title(
        title, TITLE_SUMMARY_MAX_CHARS, TITLE_SUMMARY_PROMPT_MIN_CHARS,
        feedback=result.get("reason") or "输出不合规",
        temperature=TITLE_RETRY_TEMPERATURE,
    )
    return _validate_ai_title_summary_result(_parse_title_summary_result(raw2), original_title=title)




def _process_article_title(article, config):
    title = source_article_title(article)
    article_id = article["id"]
    cached = _get_ai_result(article_id) or {}
    changed = False
    svc = None
    for kind in ("title_translation", "title_summary", "translated_title_summary"):
        # Re-evaluate after translating: a short original can have a long translation.
        if not _pending_title_tasks(title, cached, config)[kind]:
            continue

        @track_generation(kind)
        def generate_and_save(article_id):
            nonlocal svc
            if svc is None:
                svc = _title_service(config)
            if kind == "title_translation":
                result = _translate_title_with_retry(svc, title)
            elif kind == "title_summary":
                raw = svc.chat([
                    {"role": "system", "content": "Shorten the headline. Keep exactly the original language, facts and numbers. Do not translate. Return JSON with one key: title."},
                    {"role": "user", "content": title},
                ], max_tokens=300, temperature=0.2)
                result = _validate_ai_title_summary_result(_parse_title_summary_result(raw), original_title=title)
                if _needs_translation(title) and not _needs_translation(result.get("title") or ""):
                    raise ValueError("invalid original-language short title")
            else:
                result = _summarize_title_with_retry(svc, cached["title_translation"])
            if not result["valid"]:
                raise ValueError(result.get("reason") or "invalid title result")
            if not _save_title_result(article_id, kind, title=result["title"], expected_title=title):
                raise RuntimeError("Could not save title result")
            return result["title"]

        try:
            cached[kind] = generate_and_save(article_id)
            cached[kind + "_error"] = None
            cached[kind + "_error_at"] = None
            changed = True
        except Exception as exc:
            # Translation, original shortening and translated shortening are
            # independent jobs; one failure must not suppress another job.
            try:
                if not _save_title_result(article_id, kind, error=exc, expected_title=title):
                    return changed
            except Exception:
                app.logger.exception("Could not record %s failure for article %s", kind, article_id)
    return changed



def _run_auto_title_process_once():
    """Translate and shorten today's titles for opted-in users."""
    if not _auto_title_process_lock.acquire(blocking=False):
        return
    try:
        users = _get_auto_title_process_users()
        if not users:
            return
        for config in users:
            articles = _fetch_title_process_articles(config, AUTO_TITLE_PROCESS_BATCH_LIMIT)
            if not articles:
                continue
            print(f"[auto-title] User {config['user_id']}: processing {len(articles)} title(s)")
            for article in articles:
                try:
                    if _process_article_title(article, config):
                        print(f"[auto-title] Updated article {article['id']}: {article.get('title', '')[:50]}")
                except Exception as e:
                    safe_error = _redact_secrets(e)
                    print(f"[auto-title] Article {article.get('id')}: failed: {safe_error}")
    finally:
        _auto_title_process_lock.release()


def _auto_title_process_loop():
    """Background loop for fast title translation/shortening."""
    import time as _time
    _time.sleep(20)
    while True:
        try:
            _run_auto_title_process_once()
        except Exception as e:
            print(f"[auto-title] Error in loop: {e}")
        _time.sleep(AUTO_TITLE_PROCESS_INTERVAL_SECONDS)


def _get_source_classification_users() -> list[dict]:
    """The single server credential set for global source classification."""
    try:
        sys_config = get_system_ai_config()
        if not sys_config or not sys_config.get("enabled") or not sys_config.get("api_key"):
            return []
        return [{
            "user_id": 0,
            "endpoint": sys_config["endpoint"],
            "model": sys_config["model"],
            "api_key": sys_config["api_key"],
            "provider_type": sys_config.get("provider_type", "openai"),
            "enabled": sys_config.get("enabled", 1),
        }]
    except Exception as e:
        print(f"[source-classify] server API config error: {e}")
        return []


def _classify_source_batch(config: dict, limit: int = AUTO_SOURCE_CLASSIFY_BATCH_LIMIT,
                           force: bool = False) -> dict:
    """Classify site-wide source labels using the administrator system API."""
    conn = _get_news_db()
    if not conn:
        return {"processed": [], "failed": [], "remaining": 0}
    ensure_article_sources(conn)
    rows = source_rows(conn)
    candidates = [
        row for row in rows
        if row.get("source")
        and not row.get("alias_target")
        and not row.get("user_override")
        and row.get("status") != "manual"
        and (
            force
            or row.get("status") in ("pending", "failed")
            or (
                row.get("status") == "classified"
                and (row.get("confidence") or 0) < 0.6
            )
        )
    ][:limit]

    categories = [row for row in category_definitions(conn) if not row.get("is_system")]
    category_keys = {row["category"] for row in categories}

    svc = _SystemAIService(
        "订阅源分类",
        api_key=config["api_key"],
        endpoint=config["endpoint"],
        model=config["model"],
        provider_type=config.get("provider_type", "openai"),
    )
    processed = []
    failed = []
    for row in candidates:
        source = row["source"]
        titles = recent_titles_for_source(conn, source, limit=8)
        # Extract domains from recent article bodies for stronger AI signal
        domains = _extract_domains_for_source(conn, source)
        try:
            result = svc.classify_source(source, titles, domains=domains, categories=categories)
            confidence = float(result.get("confidence") or 0)
            category = result.get("category") or ""
            label = result.get("label") or row.get("label") or source
            if category in category_keys and confidence >= 0.85:
                saved = update_source_category(
                    conn, source, category, label, status="classified",
                    confidence=confidence, reason=result.get("reason") or "AI classified",
                    sample_titles=titles,
                )
                processed.append(saved)
            else:
                conn.execute(
                    "UPDATE source_categories SET suggested_category = ?, suggested_label = ?, "
                    "suggested_confidence = ?, reason = ?, sample_titles = ?, status = 'review' "
                    "WHERE source = ? AND status != 'manual'",
                    (category if category in category_keys else None, label, confidence,
                     result.get("reason") or "AI suggestion requires review",
                     json.dumps(titles, ensure_ascii=False), source),
                )
                conn.commit()
                processed.append({"source": source, "suggestion": result, "status": "review"})
        except Exception:
            app.logger.exception("Source classification failed for %s", source)
            try:
                update_source_category(
                    conn,
                    source,
                    row.get("category") or "Info",
                    row.get("label") or source,
                    status="failed",
                    reason="classification failed",
                    sample_titles=titles,
                )
            except Exception:
                pass
            failed.append({"source": source, "error": "classification failed"})

    remaining = [
        row for row in source_rows(conn)
        if not row.get("alias_target")
        and not row.get("user_override")
        and row.get("status") in ("pending", "failed")
    ]
    return {
        "processed": processed,
        "failed": failed,
        "remaining": len(remaining),
    }


def _extract_domains_for_source(conn, source: str) -> list[str]:
    """Extract unique domain names from recent articles of a given source."""
    try:
        rows = conn.execute(
            "SELECT body_html, telegraph_url FROM articles "
            "WHERE COALESCE(NULLIF(group_source, ''), source) = ? "
            "AND (body_html != '' OR telegraph_url != '') "
            "ORDER BY timestamp DESC LIMIT 5",
            (source,),
        ).fetchall()
    except Exception:
        return []
    all_domains = []
    seen = set()
    for row in rows:
        html = (row["body_html"] or "") + " " + (row["telegraph_url"] or "")
        for domain in extract_domains_from_html(html):
            if domain not in seen:
                seen.add(domain)
                all_domains.append(domain)
    return all_domains[:10]


_source_classify_jobs = {}
_source_classify_jobs_lock = threading.Lock()


def _update_source_classify_job(job_id: str, **updates):
    updates["updated_at"] = time.time()
    with _source_classify_jobs_lock:
        if job_id in _source_classify_jobs:
            _source_classify_jobs[job_id].update(updates)


def _run_source_classify_job(job_id: str, user_id: int, config: dict, force: bool):
    _update_source_classify_job(job_id, status="running")
    processed_total = 0
    failed_total = 0
    remaining = 0
    try:
        config = dict(config)
        config["user_id"] = user_id
        for _ in range(200):
            result = _classify_source_batch(config, limit=50, force=force)
            processed = len(result.get("processed") or [])
            failed = len(result.get("failed") or [])
            remaining = int(result.get("remaining") or 0)
            processed_total += processed
            failed_total += failed
            _update_source_classify_job(
                job_id,
                processed=processed_total,
                failed=failed_total,
                remaining=remaining,
            )
            if remaining <= 0:
                break
            if processed == 0:
                break
            # With force=True, one pass over non-manual sources is enough.
            if force:
                break
        _update_source_classify_job(
            job_id,
            status="completed",
            processed=processed_total,
            failed=failed_total,
            remaining=remaining,
        )
    except Exception:
        app.logger.exception("Source classification job failed")
        _update_source_classify_job(job_id, status="failed", error="classification failed")


def _run_auto_source_classification_once():
    if not _auto_source_classify_lock.acquire(blocking=False):
        return
    try:
        configs = _get_source_classification_users()
        if not configs:
            return
        for config in configs:
            result = _classify_source_batch(config, AUTO_SOURCE_CLASSIFY_BATCH_LIMIT)
            if result["processed"] or result["failed"]:
                print(
                    f"[source-classify] user={config['user_id']} processed="
                    f"{len(result['processed'])} failed={len(result['failed'])} "
                    f"remaining={result['remaining']}"
                )
            if result["remaining"] == 0:
                break
    finally:
        _auto_source_classify_lock.release()


def _auto_source_classification_loop():
    import time as _time
    _time.sleep(90)
    cleanup_counter = 0
    while True:
        try:
            _run_auto_source_classification_once()
        except Exception as e:
            print(f"[source-classify] Error in loop: {e}")
        # Periodically discover new sources and clean up empty ones (every 10 cycles)
        cleanup_counter += 1
        if cleanup_counter % 10 == 0:
            try:
                conn = _get_news_db()
                if conn:
                    result = maintain_source_categories(conn, force=True)
                    conn.commit()
                    if result.get("discovered") or result.get("deleted"):
                        print(
                            f"[source-maintenance] discovered {result.get('discovered', 0)}, "
                            f"removed {result.get('deleted', 0)} stale source(s)"
                        )
            except Exception as e:
                print(f"[source-maintenance] Error: {e}")
        _time.sleep(AUTO_SOURCE_CLASSIFY_INTERVAL_SECONDS)


def _run_auto_summary_once():
    """Fill cached summaries in small batches so daily summaries can reuse them."""
    if not _auto_summary_lock.acquire(blocking=False):
        return
    try:
        users = _get_auto_summary_users()
        if not users:
            return

        for config in users:
            articles = _fetch_unsummarized_articles(AUTO_SUMMARY_BATCH_LIMIT)
            if not articles:
                continue
            print(f"[auto-summary] User {config['user_id']}: summarizing {len(articles)} article(s)")
            for article in articles:
                try:
                    summary, cached = _generate_article_summary(article["id"], config)
                    if not cached:
                        print(f"[auto-summary] Cached summary for article {article['id']}: {article.get('title', '')[:50]}")
                except Exception as e:
                    safe_error = _redact_secrets(e)
                    _save_ai_result(article["id"], summary_error=safe_error)
                    print(f"[auto-summary] Article {article.get('id')}: failed: {safe_error}")
    finally:
        _auto_summary_lock.release()


def _auto_summary_loop():
    """Background loop for opt-in automatic article summaries."""
    import time as _time
    _time.sleep(45)
    while True:
        try:
            _run_auto_summary_once()
        except Exception as e:
            print(f"[auto-summary] Error in loop: {e}")
        _time.sleep(AUTO_SUMMARY_INTERVAL_SECONDS)


@app.route("/ai/daily-summary/regenerate", methods=["POST"])
@require_role("admin")
def admin_regenerate_daily_summary():
    result = _broadcast_daily_summary(regenerate=True)
    if result["status"] == "skipped":
        message = ("每日总结正在生成，请稍后再试" if result["reason"] == "generation already running"
                   else "服务器已暂停每日总结，请先启用并保存设置")
        return jsonify(error=message), 409
    if result["status"] == "error":
        return jsonify(error=result["reason"]), 502
    return jsonify(result)


@app.route("/ai/daily-summary/send", methods=["POST"])
@require_role("admin")
def ai_daily_summary_send():
    """Manually force-send today's shared daily summary now (bypasses the fixed send window)."""
    result = _broadcast_daily_summary(force=True)
    return jsonify(result)


def _fetch_recent_articles(limit: int = 20) -> list[dict]:
    """Fetch most recent articles from news.db."""
    import sqlite3
    if not os.path.exists(NEWS_DB):
        return []
    try:
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            ensure_article_source_columns(conn)
            rows = conn.execute(
                "SELECT id, title, COALESCE(NULLIF(group_source, ''), source) AS source, "
                "       feed_source, group_source, publisher_domain, origin_source, "
                "       date, time FROM articles ORDER BY timestamp DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


# ─── Dedup helper ──────────────────────────────────────────


def _dedup_articles(articles: list[dict]) -> list[dict]:
    """Remove duplicate/similar articles. Prefers articles with body content.

    Heuristic: same normalized title → same event → keep first with body.
    """
    best_by_title = {}
    untitled = []
    for a in articles:
        title = (a.get("title") or "").strip().lower()
        # Normalize whitespace and common quote characters.
        normalized = re.sub("[\\s\"'“”‘’「」『』]+", " ", title).strip()
        if not normalized:
            untitled.append(a)
            continue
        existing = best_by_title.get(normalized)
        if existing is None or (a.get("body_html") and not existing.get("body_html")):
            best_by_title[normalized] = a
    return untitled + list(best_by_title.values())


def _attach_digest_source_evidence(article):
    from fetcher import bottom_source_links
    from source_categories import lookup_source_by_domain

    domain = article.get("publisher_domain")
    origin = article.get("origin_source") or ""
    for link in bottom_source_links(article.get("body_html")):
        if link["via"] and link["group"] in {"路透社", "美联社", "法新社"}:
            article["wire_source"] = link["group"]
        if (link["domain"] and link["domain"] == domain and not link["via"]
                and not article.get("original_url")):
            parsed = urlsplit(link["url"])
            if parsed.path.strip("/"):
                article["original_url"] = link["url"]
                query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                         if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"}]
                article["canonical_url"] = urlunsplit((
                    "https", parsed.hostname.removeprefix("www."), parsed.path.rstrip("/"),
                    urlencode(sorted(query)), "",
                ))
    attribution = lookup_source_by_domain([origin])
    if attribution and attribution[0] in {"路透社", "美联社", "法新社"}:
        article["wire_source"] = attribution[0]
    elif re.fullmatch(r"路透社|美联社|法新社|Reuters|Associated Press|AFP", origin.strip(), re.I):
        article["wire_source"] = {"reuters": "路透社", "associated press": "美联社",
                                  "afp": "法新社"}.get(origin.strip().lower(), origin.strip())


def _fetch_articles_by_date(date_str: str, include_ai_summary: bool = True, *, window=None) -> list[dict]:
    """Fetch all arrivals in the digest cutoff window with cached event signals."""
    import sqlite3
    if not os.path.exists(NEWS_DB):
        return []
    try:
        _init_ai_results_table()
        # Resolve the schedule before opening a schema-writing transaction below.
        start, cutoff = window or _digest_window(date_str)
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            ensure_article_schema(conn)
            init_source_categories(conn)
            summary_expr = (
                "COALESCE(NULLIF(r.summary, ''), a.summary)"
                if include_ai_summary else "a.summary"
            )
            rows = conn.execute(
                "SELECT a.id, a.title, COALESCE(NULLIF(a.group_source, ''), a.source) AS source, "
                "a.origin_source, a.publisher_domain, a.date, a.time, a.body_html, a.ingested_at, "
                "a.original_title, a.title_source, "
                "COALESCE(NULLIF(r.translated_title_summary, ''), NULLIF(r.title_translation, ''), "
                "NULLIF(r.title_summary, '')) AS standard_title, "
                f"{summary_expr} AS summary, "
                "a.telegraph_url, r.digest_signals_json, r.digest_signals_version, "
                "COALESCE(d.category, ?) AS category "
                "FROM articles a "
                "LEFT JOIN ai_results r ON r.article_id = a.id "
                "LEFT JOIN source_categories sc ON sc.source = COALESCE(NULLIF(a.group_source, ''), a.source) "
                "LEFT JOIN source_category_definitions d ON d.category = sc.category AND d.enabled = 1 "
                "WHERE a.ingested_at >= ? AND a.ingested_at < ? ORDER BY a.ingested_at ASC, a.id ASC",
                (UNCATEGORIZED, start, cutoff),
            ).fetchall()
        article_origin = public_site_origin() or ""
        legacy_schema = _digest_category_schema(CATEGORY_NAMES)
        result = []
        for row in rows:
            article = dict(row)
            try:
                article["digest_signals"] = (json.loads(article["digest_signals_json"])
                    if article["digest_signals_version"] == SIGNAL_VERSION else None)
                if isinstance(article["digest_signals"], dict) and article["digest_signals"]:
                    article["digest_signals"].setdefault("category_schema", legacy_schema)
                else:
                    article["digest_signals"] = None
            except (TypeError, json.JSONDecodeError):
                article["digest_signals"] = None
            article["original_title"] = source_article_title(article)
            _attach_digest_source_evidence(article)
            article["url"] = article_permalink(article.get("date") or "", article["id"], article_origin)
            result.append(article)
        return result
    except Exception:
        return []


def _save_digest_signals(article_id: int, signals: dict) -> bool:
    return _save_digest_signals_batch([(article_id, signals)])


def _save_digest_signals_batch(items: list[tuple[int, dict]]) -> bool:
    if not items:
        return True
    if not os.path.exists(NEWS_DB) or not _init_ai_results_table():
        return False
    try:
        with _news_db_conn() as conn:
            conn.executemany(
                "INSERT INTO ai_results "
                "(article_id, digest_signals_json, digest_signals_version, digest_signals_generated_at) "
                "VALUES (?, ?, ?, datetime('now')) "
                "ON CONFLICT(article_id) DO UPDATE SET "
                "digest_signals_json = excluded.digest_signals_json, "
                "digest_signals_version = excluded.digest_signals_version, "
                "digest_signals_generated_at = excluded.digest_signals_generated_at",
                [(article_id, json.dumps(signals, ensure_ascii=False), SIGNAL_VERSION)
                 for article_id, signals in items],
            )
            conn.commit()
        return True
    except Exception:
        app.logger.exception("Could not save digest signals")
        return False


def _fetch_unsummarized_articles(limit: int = AUTO_SUMMARY_BATCH_LIMIT) -> list[dict]:
    """Fetch recent arrivals, retrying failures only within the same 24-hour window."""
    import sqlite3
    if not os.path.exists(NEWS_DB):
        return []
    try:
        _init_ai_results_table()
        recent_start = int(time.time()) - 86400
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            ensure_article_source_columns(conn)
            rows = conn.execute(
                "SELECT a.id, a.title, COALESCE(NULLIF(a.group_source, ''), a.source) AS source, "
                "a.origin_source, a.summary, a.body_html "
                "FROM articles a "
                "LEFT JOIN ai_results r ON r.article_id = a.id "
                "WHERE a.ingested_at >= ? "
                "AND (r.summary IS NULL OR r.summary = '') "
                "AND (r.summary_error_at IS NULL OR datetime(r.summary_error_at, '+6 hours') < datetime('now')) "
                "AND (a.body_html != '' OR a.summary != '') "
                "ORDER BY a.ingested_at ASC LIMIT ?",
                (recent_start, limit),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _fetch_article_body(article_id: int) -> dict | None:
    """Fetch full article body from news.db."""
    import sqlite3
    if not os.path.exists(NEWS_DB):
        return None
    try:
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            ensure_article_source_columns(conn)
            row = conn.execute(
                "SELECT id, title, COALESCE(NULLIF(group_source, ''), source) AS source, "
                "origin_source, summary, body_html FROM articles WHERE id = ?",
                (article_id,),
            ).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


# ─── AI Results Cache (prevent duplicate generation) ────────

# ai_results migrations can issue CREATE/ALTER statements.  They need the
# same single-flight protection as the article-schema migration, but callers
# can point NEWS_DB at a different file during tests or runtime maintenance.
_ai_results_schema_lock = threading.RLock()
_ai_results_schema_ready_paths: set[str] = set()
_ai_results_schema_file_ids: dict[str, tuple[int, int]] = {}


def _add_ai_results_column_if_missing(conn, cols: set[str], name: str, col_type: str) -> None:
    if name not in cols:
        conn.execute(f"ALTER TABLE ai_results ADD COLUMN {name} {col_type}")
        cols.add(name)


def _init_ai_results_table() -> bool:
    """Create and latch the ai_results schema for the current news database."""
    import sqlite3
    db_path = os.path.abspath(NEWS_DB)
    if not os.path.exists(db_path):
        return False
    with _ai_results_schema_lock:
        # Recheck under the lock: a database can disappear between the initial
        # fast-path check and acquiring the process-wide initializer lock.
        if not os.path.exists(db_path):
            return False
        file_stat = os.stat(db_path)
        file_id = (file_stat.st_dev, file_stat.st_ino)
        if db_path in _ai_results_schema_ready_paths and _ai_results_schema_file_ids.get(db_path) == file_id:
            return True
        try:
            with _news_db_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS ai_results (
                        article_id   INTEGER PRIMARY KEY,
                        summary      TEXT,
                        translation  TEXT,
                        translation_updated_at TEXT,
                        title_summary TEXT,
                        title_summary_error TEXT,
                        title_summary_error_at TEXT,
                        title_translation_error TEXT,
                        title_translation_error_at TEXT,
                        title_summary_provider TEXT,
                        title_summary_model TEXT,
                        title_summary_by_user_id INTEGER,
                        summary_provider TEXT,
                        summary_model TEXT,
                        summary_by_user_id INTEGER,
                        summary_generated_at TEXT,
                        translation_provider TEXT,
                        translation_model TEXT,
                        translation_by_user_id INTEGER,
                        translation_generated_at TEXT,
                        summary_error TEXT,
                        summary_error_at TEXT,
                        digest_signals_json TEXT,
                        digest_signals_version INTEGER,
                        digest_signals_generated_at TEXT,
                        updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
                    )
                """)
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(ai_results)").fetchall()
                }
                _add_ai_results_column_if_missing(conn, cols, "summary_error", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "summary_error_at", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "digest_signals_json", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "digest_signals_version", "INTEGER")
                _add_ai_results_column_if_missing(conn, cols, "digest_signals_generated_at", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "translation_updated_at", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "title_summary", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "title_summary_error", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "title_summary_error_at", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "title_translation_error", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "title_translation_error_at", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "title_summary_provider", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "title_summary_model", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "title_summary_by_user_id", "INTEGER")
                _add_ai_results_column_if_missing(conn, cols, "summary_provider", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "summary_model", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "summary_by_user_id", "INTEGER")
                _add_ai_results_column_if_missing(conn, cols, "summary_generated_at", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "translation_provider", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "translation_model", "TEXT")
                _add_ai_results_column_if_missing(conn, cols, "translation_by_user_id", "INTEGER")
                _add_ai_results_column_if_missing(conn, cols, "translation_generated_at", "TEXT")
                if "updated_at" not in cols:
                    conn.execute("ALTER TABLE ai_results ADD COLUMN updated_at TEXT")
                    conn.execute("UPDATE ai_results SET updated_at = datetime('now') WHERE updated_at IS NULL")
                from server_ai_store import migrate_results
                migration_report = migrate_results(conn)
                ensure_result_versions(conn)
                conn.commit()
            if migration_report is not None:
                app.logger.info("Server AI migration completed: %s", migration_report)
            # Do not latch until commit completed and the connection context
            # closed successfully. A failed initializer must remain retryable.
            _ai_results_schema_ready_paths.add(db_path)
            _ai_results_schema_file_ids[db_path] = file_id
            return True
        except sqlite3.OperationalError as exc:
            if "duplicate column name" in str(exc).lower():
                # Another process added the column while we waited for the
                # write lock. The schema is now current; latch so we skip
                # the PRAGMA+ALTER on the next call.
                with _news_db_conn() as conn:
                    current = {
                        row[1]
                        for row in conn.execute("PRAGMA table_info(ai_results)").fetchall()
                    }
                expected = {
                    "summary_error", "summary_error_at", "translation_updated_at",
                    "title_summary", "title_summary_error", "title_summary_error_at",
                    "title_translation_error", "title_translation_error_at",
                    "translated_title_summary_error", "translated_title_summary_error_at",
                    "title_summary_provider", "title_summary_model",
                    "title_summary_by_user_id", "summary_provider", "summary_model",
                    "summary_by_user_id", "summary_generated_at",
                    "translation_provider", "translation_model",
                    "translation_by_user_id", "translation_generated_at", "updated_at",
                    "digest_signals_json", "digest_signals_version", "digest_signals_generated_at",
                }
                if expected.issubset(current):
                    _ai_results_schema_ready_paths.add(db_path)
                    _ai_results_schema_file_ids[db_path] = file_id
                    return True
                app.logger.warning("[ai-results] schema init raced but still incomplete: %s", exc)
                return False
            app.logger.exception("[ai-results] schema initialization failed: %s", exc)
            return False
        except Exception as exc:
            app.logger.exception("[ai-results] schema initialization failed: %s", exc)
            return False


def _get_ai_result(article_id: int, *, strict: bool = False) -> dict | None:
    """Get cached AI result (summary/translation) for an article."""
    import sqlite3
    if not os.path.exists(NEWS_DB):
        return None
    try:
        with _news_db_conn() as conn:
            conn.row_factory = sqlite3.Row
            _init_ai_results_table()
            version_column = ", (SELECT version FROM ai_result_versions v WHERE v.article_id=ai_results.article_id) AS version" if strict else ""
            row = conn.execute(
                "SELECT * " + version_column + " FROM ai_results WHERE article_id = ?",
                (article_id,),
            ).fetchone()
        return dict(row) if row else None
    except Exception:
        if strict:
            raise
        return None


_SANITIZE_ALLOWED_TAGS = {
    "p", "br", "b", "strong", "i", "em", "u", "s", "a", "ul", "ol", "li",
    "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "dd", "dt", "dl",
    "figure", "figcaption", "img", "span", "div", "table", "thead", "tbody",
    "tr", "td", "th", "code", "pre", "sub", "sup", "hr",
}
_SANITIZE_ALLOWED_ATTRS = {"a": {"href"}, "img": {"src", "alt"}}


def _sanitize_translated_html(html: str) -> str:
    """Whitelist-sanitize AI-translated article HTML before it enters the
    shared cache.

    Manual translate/summarize results come from whichever user happened to
    trigger them (browser-generated with their own API key), and even
    admin-driven auto-translation results come from an LLM reading
    attacker-influenced article text — never trust returned HTML as safe to
    innerHTML-render for every other user without stripping scripts, event
    handlers, and javascript:/data: URLs first.
    """
    if not html:
        return html
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(True):
        if tag.name not in _SANITIZE_ALLOWED_TAGS:
            tag.unwrap()
            continue
        allowed_attrs = _SANITIZE_ALLOWED_ATTRS.get(tag.name, set())
        for attr in list(tag.attrs.keys()):
            if attr not in allowed_attrs:
                del tag[attr]
        if tag.name == "a" and tag.get("href"):
            href = tag["href"].strip()
            if not re.match(r"^https?://|^mailto:", href, re.I):
                del tag["href"]
            else:
                tag["rel"] = "noopener noreferrer"
                tag["target"] = "_blank"
        if tag.name == "img" and tag.get("src"):
            src = tag["src"].strip()
            # Allow absolute http(s) URLs and our own same-origin image proxy
            # endpoints. The manual-translate flow feeds already-proxied body
            # HTML (img src="/img-cache?url=...") through here, so an https-only
            # rule silently strips *every* image from the translated result.
            # These relative URLs only ever load an image via our own cache; the
            # real risk this guards against is javascript:/data: srcs.
            if not re.match(r"^https?://|^/img-(?:cache|proxy)\?", src, re.I):
                tag.decompose()
    return str(soup)


def _sanitize_plain_text(text: str, max_len: int = 4000) -> str:
    """Strip any HTML markup for values that must always be plain text."""
    if not text:
        return text
    cleaned = BeautifulSoup(text, "html.parser").get_text()
    return cleaned.strip()[:max_len]


def _sanitize_translation_payload(translation: str) -> str:
    stripped = translation.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            return _sanitize_translated_html(translation)
        data["html"] = _sanitize_translated_html(data.get("html") or "")
        data["title"] = _sanitize_plain_text(data.get("title") or "", max_len=300)
        return json.dumps(data, ensure_ascii=False)
    if stripped.startswith("["):
        # Legacy per-segment array shape ([{"id":0,"text":"<b>..</b>"}, ...]) —
        # no live route writes this anymore, but sanitize each item's HTML
        # defensively in case old data ever gets re-saved through here.
        try:
            items = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            return _sanitize_translated_html(translation)
        if not isinstance(items, list):
            return _sanitize_translated_html(translation)
        for item in items:
            if isinstance(item, dict) and "text" in item:
                item["text"] = _sanitize_translated_html(item.get("text") or "")
        return json.dumps(items, ensure_ascii=False)
    return _sanitize_translated_html(translation)


def _save_ai_result(article_id: int, summary: str | None = None,
                    translation: str | None = None,
                    summary_error: str | None = None,
                    title_summary: str | None = None,
                    title_summary_error: str | None = None,
                    title_summary_provider: str | None = None,
                    title_summary_model: str | None = None,
                    title_summary_by_user_id: int | None = None,
                    title_translation_error: str | None = None,
                    clear_title_translation_error: bool = False,
                    summary_provider: str | None = None,
                    summary_model: str | None = None,
                    summary_by_user_id: int | None = None,
                    summary_generated_at: str | None = None,
                    translation_provider: str | None = None,
                    translation_model: str | None = None,
                    translation_by_user_id: int | None = None,
                    translation_generated_at: str | None = None) -> bool:
    """Save or update AI result for an article."""
    import sqlite3
    if summary is not None:
        summary = _sanitize_plain_text(summary)
    if translation is not None:
        translation = _sanitize_translation_payload(translation)
    if summary_error is not None:
        summary_error = _redact_secrets(summary_error)
    if title_summary_error is not None:
        title_summary_error = _redact_secrets(title_summary_error)
    if title_translation_error is not None:
        title_translation_error = _redact_secrets(title_translation_error)
    if not os.path.exists(NEWS_DB):
        return False
    conn = None
    try:
        conn = _news_db_connect()
        _init_ai_results_table()
        conn.execute(
            """
            INSERT INTO ai_results
            (article_id, summary, translation, translation_updated_at, summary_error, summary_error_at,
             title_summary, title_summary_error, title_summary_error_at,
             title_translation_error, title_translation_error_at,
             title_summary_provider, title_summary_model, title_summary_by_user_id)
            VALUES (?, ?, ?, NULL, ?, CASE WHEN ? IS NULL THEN NULL ELSE datetime('now') END,
                    ?, ?, CASE WHEN ? IS NULL THEN NULL ELSE datetime('now') END,
                    ?, CASE WHEN ? IS NULL THEN NULL ELSE datetime('now') END,
                    ?, ?, ?)
            ON CONFLICT(article_id) DO UPDATE SET
                summary = COALESCE(excluded.summary, summary),
                translation = COALESCE(excluded.translation, translation),
                translation_updated_at = CASE
                    WHEN excluded.translation IS NOT NULL THEN datetime('now')
                    ELSE translation_updated_at
                END,
                summary_error = CASE
                    WHEN excluded.summary IS NOT NULL THEN NULL
                    WHEN excluded.summary_error IS NOT NULL THEN excluded.summary_error
                    ELSE summary_error
                END,
                summary_error_at = CASE
                    WHEN excluded.summary IS NOT NULL THEN NULL
                    WHEN excluded.summary_error IS NOT NULL THEN datetime('now')
                    ELSE summary_error_at
                END,
                title_summary = COALESCE(excluded.title_summary, title_summary),
                title_summary_error = CASE
                    WHEN excluded.title_summary IS NOT NULL THEN NULL
                    WHEN excluded.title_summary_error IS NOT NULL THEN excluded.title_summary_error
                    ELSE title_summary_error
                END,
                title_summary_error_at = CASE
                    WHEN excluded.title_summary IS NOT NULL THEN NULL
                    WHEN excluded.title_summary_error IS NOT NULL THEN datetime('now')
                    ELSE title_summary_error_at
                END,
                title_translation_error = CASE
                    WHEN ? = 1 THEN NULL
                    WHEN excluded.title_translation_error IS NOT NULL THEN excluded.title_translation_error
                    ELSE title_translation_error
                END,
                title_translation_error_at = CASE
                    WHEN ? = 1 THEN NULL
                    WHEN excluded.title_translation_error IS NOT NULL THEN datetime('now')
                    ELSE title_translation_error_at
                END,
                title_summary_provider = COALESCE(excluded.title_summary_provider, title_summary_provider),
                title_summary_model = COALESCE(excluded.title_summary_model, title_summary_model),
                title_summary_by_user_id = COALESCE(excluded.title_summary_by_user_id, title_summary_by_user_id),
                updated_at = datetime('now')
            """,
            (
                article_id,
                summary,
                translation,
                summary_error[:500] if summary_error else None,
                summary_error,
                title_summary,
                title_summary_error[:500] if title_summary_error else None,
                title_summary_error,
                title_translation_error[:500] if title_translation_error else None,
                title_translation_error,
                title_summary_provider,
                title_summary_model,
                title_summary_by_user_id,
                1 if clear_title_translation_error else 0,
                1 if clear_title_translation_error else 0,
            ),
        )
        if summary is not None:
            conn.execute(
                """
                UPDATE ai_results SET
                    summary_provider = ?,
                    summary_model = ?,
                    summary_by_user_id = ?,
                    summary_generated_at = COALESCE(?, datetime('now'))
                WHERE article_id = ?
                """,
                (
                    summary_provider,
                    summary_model,
                    summary_by_user_id,
                    summary_generated_at,
                    article_id,
                ),
            )
        if translation is not None:
            conn.execute(
                """
                UPDATE ai_results SET
                    translation_provider = ?,
                    translation_model = ?,
                    translation_by_user_id = ?,
                    translation_generated_at = COALESCE(?, datetime('now'))
                WHERE article_id = ?
                """,
                (
                    translation_provider,
                    translation_model,
                    translation_by_user_id,
                    translation_generated_at,
                    article_id,
                ),
            )
        for field, value in (("summary", summary), ("translation", translation), ("title_summary", title_summary)):
            if value is not None:
                conn.execute("UPDATE ai_results SET " + field + "_source='server' WHERE article_id=?", (article_id,))
        conn.commit()
        return True
    except Exception:
        app.logger.exception("Failed to save shared AI result for article %s", article_id)
        return False
    finally:
        if conn:
            conn.close()


# ─── AI Result Cache (read-only) ──────────────────────────


def _publish_translation_update(article_id: int):
    """Publish a completed automatic full-body translation writeback.

    This is intentionally separate from ``_save_ai_result`` because manual
    browser translations are cache-only and must not invalidate article detail
    caches before their underlying ``articles.body_html`` has changed.
    """
    if not os.path.exists(NEWS_DB):
        return
    conn = None
    try:
        conn = _news_db_connect()
        _init_ai_results_table()
        conn.execute(
            """
            INSERT INTO ai_results (article_id, translation_updated_at)
            VALUES (?, strftime('%Y-%m-%d %H:%M:%f', 'now'))
            ON CONFLICT(article_id) DO UPDATE SET
                translation_updated_at = excluded.translation_updated_at,
                updated_at = datetime('now')
            """,
            (article_id,),
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


@app.route("/ai/translation-updates", methods=["GET"])
@require_role("user", "admin")
def ai_translation_updates():
    """Return IDs whose shared translation cache changed after ``since``.

    This deliberately exposes only article IDs and a cursor: the normal result
    endpoint remains responsible for applying each viewer's sharing settings.
    """
    if not ai_access(g.user_id)["view_translation"]:
        return _ai_denied()
    since = (request.args.get("since") or "").strip()
    since_ts = since
    since_id = 0
    if "|" in since:
        since_ts, since_id_text = since.rsplit("|", 1)
        try:
            since_id = int(since_id_text)
        except ValueError:
            return jsonify({"error": "invalid cursor"}), 400
        if since_id < 0:
            return jsonify({"error": "invalid cursor"}), 400
    if since:
        try:
            datetime.strptime(since_ts, "%Y-%m-%d %H:%M:%S.%f")
        except ValueError:
            try:
                datetime.strptime(since_ts, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return jsonify({"error": "invalid cursor"}), 400

    if not os.path.exists(NEWS_DB):
        return jsonify({"items": [], "cursor": since})

    conn = None
    try:
        conn = _news_db_connect()
        conn.row_factory = sqlite3.Row
        _init_ai_results_table()
        if not since:
            cursor = conn.execute(
                "SELECT strftime('%Y-%m-%d %H:%M:%f', 'now')"
            ).fetchone()[0]
            return jsonify({"items": [], "cursor": cursor})
        rows = conn.execute(
            "SELECT article_id, translation_updated_at FROM ai_results "
            "WHERE translation_updated_at IS NOT NULL "
            "AND (translation_updated_at > ? "
            "OR (translation_updated_at = ? AND article_id > ?)) "
            "ORDER BY translation_updated_at ASC, article_id ASC LIMIT 500",
            (since_ts, since_ts, since_id),
        ).fetchall()
        items = [{"id": row["article_id"]} for row in rows]
        cursor = (
            f"{rows[-1]['translation_updated_at']}|{rows[-1]['article_id']}"
            if rows else since
        )
        return jsonify({"items": items, "cursor": cursor})
    except Exception:
        return jsonify({"items": [], "cursor": since}), 500
    finally:
        if conn:
            conn.close()


def _viewer_ai_access():
    return ai_access(g.user_id)



@app.route("/ai/result-updates", methods=["GET"])
@require_role("user", "admin")
def ai_result_updates():
    if not _init_ai_results_table():
        return jsonify({"error": "result store unavailable"}), 503
    try:
        with _news_db_conn() as conn:
            payload = read_updates(conn, request.args.get("since", ""))
        payload["access"] = _viewer_ai_access()
        if not any(payload["access"].get(key) for key in PREFERENCES):
            payload["items"] = []
        response = jsonify(payload)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError:
        return jsonify({"error": "invalid cursor"}), 400


@app.route("/ai/result/<int:article_id>", methods=["GET"])
@require_role("user", "admin")
def ai_get_result(article_id):
    access = _viewer_ai_access()
    if not any(access["permissions"][key] for key in ("summary", "translation", "title_shortening")):
        return _ai_denied()
    if not _init_ai_results_table():
        return jsonify({"error": "result store unavailable"}), 503
    with _news_db_conn() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='articles'").fetchone() and not conn.execute("SELECT 1 FROM articles WHERE id=?", (article_id,)).fetchone():
            return jsonify({"error": "article not found"}), 404
    result = _public_ai_result(article_id, access)
    response = jsonify(result)
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _public_ai_result(article_id, access, *, titles_only=False):
    cached = dict(_get_ai_result(article_id, strict=True) or {})
    result = {"version": cached.get("version") or 0, "access": access, "states": {}}
    for preference, fields, kind in (
        ("view_summary", ("summary", "summary_error", "summary_error_at"), "summary"),
        ("view_translation", ("translation",), "translation"),
        ("view_title_translation", ("title_translation",), "title_translation"),
        ("view_title_shortening", ("title_summary",), "title_summary"),
    ):
        if titles_only and kind in ("summary", "translation"):
            continue
        if access[preference]:
            result.update({key: cached[key] for key in fields if cached.get(key) is not None})
            result["states"][kind] = result_state(article_id, kind, cached)
    if access["view_title_translation"] and access["view_title_shortening"]:
        result["states"]["translated_title_summary"] = result_state(article_id, "translated_title_summary", cached)
        if cached.get("translated_title_summary"):
            result["translated_title_summary"] = cached["translated_title_summary"]
    # List and detail reads share a cache in the reader. Only expose flags for
    # visible results, and never send the actual bodies in the title batch.
    if access["view_summary"]:
        result["has_summary"] = bool((cached.get("summary") or "").strip())
    if access["view_translation"]:
        _, html = _cached_full_translation(cached.get("translation"))
        if result.get("translation"):
            html = _sanitize_translated_html(html)
            result["translation"] = json.dumps({"html": html}, ensure_ascii=False)
        result["has_translation"] = bool(html.strip())
    return result


@app.route("/ai/search", methods=["GET"])
@require_role("user", "admin")
def search_visible_news():
    """Search public metadata and existing AI fields visible to this reader."""
    query = request.args.get("q", "").strip()
    page = request.args.get("page", 1, type=int)
    size = request.args.get("size", 30, type=int)
    mode = request.args.get("mode", "smart")
    if mode not in ("smart", "full") or not query or not 1 <= page <= 2**31 or not 1 <= size <= 200:
        return jsonify({"error": "invalid search parameters"}), 400
    access = _viewer_ai_access()
    conn = _get_news_db()
    if conn is None or not _init_ai_results_table():
        return jsonify({"error": "search unavailable"}), 503
    items, total = read_article_page(conn, query, page, size, access=access, full=mode == "full")
    response = jsonify(items=items, total=total, page=page, size=size, access=access)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/ai/results", methods=["GET"])
@require_role("user", "admin")
def ai_results_batch():
    raw = request.args.get("ids", "").split(",")
    if len(raw) > 200 or not all(value.isdigit() for value in raw):
        return jsonify({"error": "invalid article ids"}), 400
    if not _init_ai_results_table():
        return jsonify({"error": "result store unavailable"}), 503
    access = _viewer_ai_access()
    titles_only = request.args.get("fields") == "titles"
    response = jsonify({"items": {value: _public_ai_result(int(value), access, titles_only=titles_only) for value in dict.fromkeys(raw)}, "access": access})
    response.headers["Cache-Control"] = "private, no-store"
    return response



# ─── Source Categories ─────────────────────────────────────

def _promote_legacy_admin_source_settings(conn: sqlite3.Connection) -> None:
    """Migrate the first administrator's old private source overrides once."""
    global _legacy_admin_source_settings_promoted
    if _legacy_admin_source_settings_promoted:
        return
    try:
        with _legacy_admin_source_settings_lock:
            if _legacy_admin_source_settings_promoted:
                return
            admin = get_db().execute(
                "SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1"
            ).fetchone()
            if not admin:
                return
            promote_user_source_settings(conn, int(admin["id"]))
            _legacy_admin_source_settings_promoted = True
    except Exception as exc:
        print(f"[sources] Failed to promote legacy administrator settings: {exc}")


@app.route("/sources/public", methods=["GET"])
@app.route("/sources", methods=["GET"])
def list_sources():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    # The fetcher commits the base articles table before adding source columns.
    # PRAGMA returns no columns while the table is absent, so both startup stages
    # stay retryable without treating an incomplete schema as valid metadata.
    article_columns = {row[1] for row in conn.execute("PRAGMA table_info(articles)")}
    if not {"group_source", "source", "timestamp"}.issubset(article_columns):
        response = jsonify({"error": "source metadata not ready"})
        response.headers["Cache-Control"] = "no-store"
        return response, 503
    _promote_legacy_admin_source_settings(conn)
    read_at = time.time_ns() // 1000
    definitions = category_definitions(conn)
    all_definitions = category_definitions(conn, include_disabled=True)
    response = jsonify({
        "categories": [row["category"] for row in definitions],
        "category_names": {row["category"]: row["label"] for row in definitions},
        "category_definitions": all_definitions,
        "sources": source_rows(conn),
        "aliases": dict(conn.execute("SELECT alias_source,target_source FROM source_aliases")),
        "source_labels_read_at": read_at,
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/sources/categories", methods=["PUT", "DELETE"])
@require_role("admin")
def manage_source_categories():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="请提供分类模板"), 400
    try:
        previous = category_definitions(conn)
        complete = request.method == "PUT" and "categories" in data
        if request.method == "DELETE":
            data = {"category": data.get("category"), "deleted": True, "migration_target": data.get("target")}
        elif not complete and data.get("deleted"):
            raise ValueError("请使用删除分类接口")
        rows = save_category_template(conn, data["categories"] if complete else [data], complete=complete)
        if not sum(_digest_weights(previous).values()):
            # Completing first setup must not silently start scheduled delivery.
            save_daily_summary_config({"enabled": False})
        result = {"ok": True, "categories": [row for row in rows if row["enabled"]], "category_definitions": rows}
        if not complete and request.method == "PUT":
            result["category"] = next(row for row in rows if row["category"] == data["category"].strip())
        if request.method == "DELETE":
            result["changed"] = 1
        return jsonify(result)
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/sources/domains", methods=["GET", "PUT"])
@require_role("admin")
def manage_publisher_domains():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    if request.method == "GET":
        rows = conn.execute(
            "SELECT domain, group_source, enabled, is_builtin, updated_at "
            "FROM publisher_domains ORDER BY domain"
        ).fetchall()
        return jsonify({"domains": [dict(row) for row in rows]})
    data = request.get_json(silent=True) or {}
    try:
        row = save_publisher_domain(
            conn, str(data.get("domain", "")), str(data.get("group_source", "")),
            bool(data.get("enabled", True)),
        )
        return jsonify({"ok": True, "domain": row})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/sources/articles", methods=["GET"])
@require_role("user", "admin")
def list_source_articles():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    sources_json = (request.args.get("sources") or "").strip()
    if sources_json:
        try:
            base_sources = [
                str(item).strip()
                for item in json.loads(sources_json)
                if str(item).strip()
            ][:100]
        except (json.JSONDecodeError, TypeError, ValueError):
            return jsonify({"error": "invalid sources"}), 400
    else:
        source = (request.args.get("source") or "").strip()
        base_sources = [source] if source else []
    if not base_sources:
        return jsonify({"error": "source required"}), 400
    try:
        limit = min(max(int(request.args.get("limit", "80")), 1), 200)
    except ValueError:
        limit = 80

    sources = []
    for source in base_sources:
        sources.append(source)
        sources.extend(source_aliases_for_target(conn, source))
    sources = list(dict.fromkeys(sources))
    placeholders = ",".join("?" * len(sources))
    rows = conn.execute(
        "SELECT id, title, original_title, title_source, COALESCE(NULLIF(group_source, ''), source) AS source, "
        "       feed_source, group_source, publisher_domain, origin_source, "
        "       date, time, timestamp, thumb, has_full_content "
        f"FROM articles WHERE COALESCE(NULLIF(group_source, ''), source) IN ({placeholders}) "
        "ORDER BY timestamp DESC LIMIT ?",
        (*sources, limit),
    ).fetchall()
    return jsonify({
        "source": base_sources[0],
        "sources": sources,
        "items": apply_article_source_labels(conn, [_original_article_meta(dict(row)) for row in rows]),
    })


def _resolve_shared_source_alias_closure(
    conn: sqlite3.Connection,
    base_sources: list[str],
) -> list[str]:
    """Resolve every shared alias that transitively targets the source group."""
    normalized = list(dict.fromkeys(
        str(source).strip() for source in base_sources if str(source).strip()
    ))
    if not normalized:
        return []
    seed_values = ", ".join("(?)" for _source in normalized)
    rows = conn.execute(
        f"""
        WITH RECURSIVE source_group(source) AS (
            VALUES {seed_values}
            UNION
            SELECT aliases.alias_source
            FROM source_aliases AS aliases
            JOIN source_group AS resolved
              ON aliases.target_source = resolved.source
        )
        SELECT source FROM source_group
        """,
        normalized,
    ).fetchall()
    resolved = [
        row["source"] if isinstance(row, sqlite3.Row) else row[0]
        for row in rows
    ]
    return list(dict.fromkeys((*normalized, *resolved)))


def _delete_source_article_ids_in_transaction(
    conn: sqlite3.Connection,
    article_ids: list[int],
    *,
    deleted_by: int | None = None,
    strict_ai_results: bool = False,
) -> tuple[dict, list[int]]:
    """Delete article rows inside a caller-owned news database transaction."""
    ids = sorted({int(article_id) for article_id in article_ids if int(article_id) > 0})
    if not ids:
        return {"deleted": 0, "deleted_sources": 0}, []
    placeholders = ",".join("?" * len(ids))
    existing = conn.execute(
        f"SELECT id, title, COALESCE(NULLIF(group_source, ''), source) AS source "
        f"FROM articles WHERE id IN ({placeholders})",
        ids,
    ).fetchall()
    if not existing:
        return {"deleted": 0, "deleted_sources": 0}, []
    for row in existing:
        conn.execute(
            """
            INSERT INTO deleted_articles (article_id, title, source, deleted_by, deleted_at)
            VALUES (?, ?, ?, ?, datetime('now'))
            ON CONFLICT(article_id) DO UPDATE SET
                title = excluded.title,
                source = excluded.source,
                deleted_by = excluded.deleted_by,
                deleted_at = excluded.deleted_at
            """,
            (row["id"], row["title"] or "", row["source"] or "", deleted_by),
        )
    existing_ids = [int(row["id"]) for row in existing]
    existing_placeholders = ",".join("?" * len(existing_ids))
    cur = conn.execute(f"DELETE FROM articles WHERE id IN ({existing_placeholders})", existing_ids)
    if strict_ai_results:
        ai_results_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ai_results'"
        ).fetchone()
        if ai_results_exists:
            conn.execute(
                f"DELETE FROM ai_results WHERE article_id IN ({existing_placeholders})",
                existing_ids,
            )
    else:
        try:
            conn.execute(
                f"DELETE FROM ai_results WHERE article_id IN ({existing_placeholders})",
                existing_ids,
            )
        except sqlite3.OperationalError:
            # Preserve the public deletion helper's legacy best-effort cleanup of
            # optional AI rows. Article/tombstone deletion remains authoritative.
            pass
    return {"deleted": cur.rowcount, "deleted_sources": 0}, existing_ids


def _cleanup_deleted_article_side_effects(
    article_ids: list[int], *, maintain_image_cache: bool,
) -> None:
    """Run cross-database/cache cleanup only after news deletion commits."""
    if not article_ids:
        return
    from tts_cache import cache as tts_cache
    tts_cache.invalidate_articles(article_ids)
    placeholders = ",".join("?" * len(article_ids))
    app_db = get_db()
    app_db.execute(f"DELETE FROM favorites WHERE article_id IN ({placeholders})", article_ids)
    app_db.commit()
    if maintain_image_cache:
        threading.Thread(target=unpin_article_images, args=(article_ids,), daemon=True).start()


def _delete_article_ids(article_ids: list[int], deleted_by: int | None = None,
                        *, maintain_image_cache: bool = True,
                        cleanup_sources: bool = True) -> dict:
    """Delete articles with the existing public commit and cleanup behavior."""
    ids = sorted({int(article_id) for article_id in article_ids if int(article_id) > 0})
    if not ids:
        return {"deleted": 0, "deleted_sources": 0}
    conn = _get_news_db()
    if not conn:
        raise FileNotFoundError("news db not found")
    _ensure_news_schema(conn)
    try:
        result, existing_ids = _delete_source_article_ids_in_transaction(
            conn, ids, deleted_by=deleted_by,
        )
        if not existing_ids:
            # Honour cleanup_sources here too. A batch whose articles were all already
            # gone would otherwise still trigger the full-table stale-source scan that
            # the batched purge passes cleanup_sources=False precisely to avoid.
            return {
                "deleted": 0,
                "deleted_sources": cleanup_stale_source_categories(conn) if cleanup_sources else 0,
            }
        conn.commit()
        result["deleted_sources"] = cleanup_stale_source_categories(conn) if cleanup_sources else 0
        _cleanup_deleted_article_side_effects(
            existing_ids, maintain_image_cache=maintain_image_cache,
        )
        return result
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


@app.route("/articles", methods=["DELETE"])
@require_role("admin")
def delete_articles():
    data = request.get_json(silent=True) or {}
    raw_ids = data.get("ids") or data.get("article_ids") or []
    if not isinstance(raw_ids, list):
        return jsonify({"error": "ids must be a list"}), 400
    try:
        result = _delete_article_ids([int(item) for item in raw_ids], deleted_by=g.user_id)
    except FileNotFoundError:
        return jsonify({"error": "news db not found"}), 404
    except (TypeError, ValueError):
        return jsonify({"error": "invalid article id"}), 400
    return jsonify({"ok": True, **result})


@app.route("/articles/<int:article_id>", methods=["DELETE"])
@require_role("admin")
def delete_article(article_id):
    try:
        result = _delete_article_ids([article_id], deleted_by=g.user_id)
    except FileNotFoundError:
        return jsonify({"error": "news db not found"}), 404
    return jsonify({"ok": True, **result})


@app.route("/sources/articles", methods=["DELETE"])
@require_role("admin")
def delete_source_articles():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    data = request.get_json(silent=True) or {}
    base_sources = []
    if isinstance(data.get("sources"), list):
        base_sources = [str(item).strip() for item in data.get("sources") if str(item).strip()]
    else:
        source = (data.get("source") or "").strip()
        if source:
            base_sources = [source]
    base_sources = base_sources[:100]
    if not base_sources:
        return jsonify({"error": "source required"}), 400
    try:
        # Source/news schema bootstrap may commit migrations or seeding, so both
        # must finish before the group deletion transaction begins.
        init_source_categories(conn)
        _ensure_news_schema(conn)
    except Exception as exc:
        print(f"[sources] Failed to initialize source metadata: {exc}")
        return jsonify({"error": "failed to delete source metadata"}), 500
    try:
        conn.execute("BEGIN IMMEDIATE")
        sources = _resolve_shared_source_alias_closure(conn, base_sources)
        placeholders = ",".join("?" * len(sources))
        rows = conn.execute(
            f"SELECT id FROM articles WHERE COALESCE(NULLIF(group_source, ''), source) IN ({placeholders})",
            sources,
        ).fetchall()
        result, deleted_ids = _delete_source_article_ids_in_transaction(
            conn,
            [int(row["id"]) for row in rows],
            deleted_by=g.user_id,
            strict_ai_results=True,
        )
        result["deleted_sources"] = delete_source_metadata(conn, sources)
        conn.commit()
    except Exception as exc:
        if conn.in_transaction:
            conn.rollback()
        print(f"[sources] Failed to delete source metadata: {exc}")
        return jsonify({"error": "failed to delete source metadata"}), 500
    _cleanup_deleted_article_side_effects(deleted_ids, maintain_image_cache=True)
    return jsonify({"ok": True, "sources": sources, **result})


# ─── Server statistics & storage maintenance (admin) ───────────

def _path_size(path: str) -> int:
    """Size of a single file plus its SQLite -wal/-shm sidecars, if present."""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.path.getsize(path + suffix)
        except OSError:
            pass
    return total


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _read_int_file(path: str) -> int | None:
    try:
        with open(path) as fh:
            value = fh.read().strip()
        return int(value)
    except (OSError, ValueError):
        return None


def _host_memory_total_bytes() -> int | None:
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _refresh_process_memory(processes):
    # The supervisor wrapper also mentions refresh_server.py later in its argv.
    return next((p for p in processes if re.match(
        r"^(?:\S*/)?python[\d.]* (?:-u )?(?:\S*/)?refresh_server\.py(?: |$)",
        p.get("cmdline", ""),
    )), None)


def _container_resource_stats() -> dict:
    """Container memory/CPU with cgroup breakdown and per-process RSS.

    Fields that can't be read are returned as None so the UI shows N/A rather
    than erroring; there is no psutil dependency."""
    stats = {"mem_used_bytes": None, "mem_limit_bytes": None,
             "cpu_percent": 0.0, "cpu_count": None,
             "memory_breakdown": {}, "processes": []}
    try:
        memory = runtime_memory_snapshot()
        cgroup = memory.get("cgroup") or {}
        processes = memory.get("processes") or []
    except Exception:
        app.logger.exception("Failed to read runtime memory snapshot")
        cgroup = {}
        processes = []
    stats["memory_breakdown"] = cgroup
    stats["processes"] = processes
    stats["refresh_process"] = _refresh_process_memory(processes)
    stats["mem_used_bytes"] = cgroup.get("current_bytes")
    limit = cgroup.get("max_bytes")
    if limit is not None and not (
        cgroup.get("version") == "v1" and limit >= (1 << 62)
    ):
        stats["mem_limit_bytes"] = limit
    elif stats["mem_used_bytes"] is not None:
        stats["mem_limit_bytes"] = _host_memory_total_bytes()

    try:
        stats["cpu_count"] = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        stats["cpu_count"] = os.cpu_count()

    cgroup_v2 = os.path.exists("/sys/fs/cgroup/cgroup.controllers")

    def cpu_usage_usec() -> int | None:
        if cgroup_v2:
            try:
                with open("/sys/fs/cgroup/cpu.stat") as fh:
                    for line in fh:
                        if line.startswith("usage_usec"):
                            return int(line.split()[1])
            except (OSError, ValueError, IndexError):
                return None
            return None
        ns = _read_int_file("/sys/fs/cgroup/cpuacct/cpuacct.usage")
        return ns // 1000 if ns is not None else None

    usage = cpu_usage_usec()
    now = time.monotonic()
    if usage is not None:
        with _container_cpu_sample_lock:
            previous = _container_cpu_sample[0]
            _container_cpu_sample[0] = (usage, now)
        if previous is not None:
            previous_usage, previous_at = previous
            elapsed = now - previous_at
            if elapsed > 0:
                cpus = stats["cpu_count"] or 1
                busy = (usage - previous_usage) / (elapsed * 1_000_000 * cpus) * 100
                stats["cpu_percent"] = round(max(0.0, busy), 1)
    return stats


def _refresh_runtime_stats(http_get=None) -> dict:
    """Read refresh-process metrics without coupling tests to a real socket."""
    get = http_get or requests.get
    try:
        response = get(
            "http://127.0.0.1:8081/internal/runtime-stats",
            timeout=1,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("refresh runtime stats must be an object")
        metrics = {}
        for key in (
            "article_cache_items",
            "article_cache_bytes",
            "article_cache_inflight",
        ):
            value = payload.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"invalid refresh runtime metric: {key}")
            metrics[key] = value
        return metrics
    except (requests.RequestException, AttributeError, TypeError, ValueError):
        return {"status": "unavailable"}


def _memory_sample_once() -> dict:
    """Collect one bounded memory sample without propagating reader failures."""
    sampled_at = int(time.time())
    try:
        snapshot = runtime_memory_snapshot()
        cgroup = snapshot["cgroup"]
        processes = sorted(
            snapshot["processes"],
            key=lambda process: -(process.get("rss_bytes") or 0),
        )[:5]
        current_bytes = cgroup.get("current_bytes")
        warning = (
            isinstance(current_bytes, int)
            and not isinstance(current_bytes, bool)
            and current_bytes >= MEMORY_WARN_BYTES
        )
    except Exception as exc:
        return {
            "sampled_at": sampled_at,
            "warning": False,
            "error": f"snapshot unavailable: {exc}",
        }

    sample = {
        "sampled_at": sampled_at,
        "warning": warning,
        "cgroup": cgroup,
        "processes": processes,
        "refresh_process": _refresh_process_memory(snapshot["processes"]),
    }
    try:
        refresh_stats = _refresh_runtime_stats()
        sample["application"] = {"refresh": refresh_stats}
        if refresh_stats.get("status") == "unavailable":
            sample["error"] = "refresh unavailable"
    except Exception as exc:
        sample["application"] = {"refresh": {"status": "unavailable"}}
        sample["error"] = f"refresh unavailable: {exc}"
    return sample


def _memory_monitor_loop(
    *,
    sample_once=None,
    sleep_fn=None,
    interval_seconds: int | None = None,
) -> None:
    """Log compact memory samples forever from this single worker thread."""
    sampler = sample_once or _memory_sample_once
    sleeper = sleep_fn or time.sleep
    interval = (
        MEMORY_MONITOR_INTERVAL_SECONDS
        if interval_seconds is None
        else max(10, interval_seconds)
    )
    while True:
        try:
            sample = sampler()
        except Exception as exc:
            sample = {
                "sampled_at": int(time.time()),
                "warning": False,
                "error": f"memory sample failed: {exc}",
            }
        print(
            "[memory] "
            + json.dumps(sample, separators=(",", ":"), ensure_ascii=False),
            flush=True,
        )
        sleeper(interval)


_memory_monitor_thread: threading.Thread | None = None
_memory_monitor_thread_lock = threading.Lock()


def _announce_memory_monitor_started() -> None:
    """Keep lifecycle notices outside the reserved JSON sample prefix."""
    print("[memory-monitor] Background memory monitor thread started")


def _start_memory_monitor_thread(*, thread_factory=None):
    """Start at most one monitor daemon; importing this module never calls it."""
    global _memory_monitor_thread
    if not MEMORY_MONITOR_ENABLED:
        return None
    factory = thread_factory or threading.Thread
    with _memory_monitor_thread_lock:
        if (
            _memory_monitor_thread is not None
            and _memory_monitor_thread.is_alive()
        ):
            return _memory_monitor_thread

        candidate = factory(
            target=_memory_monitor_loop,
            daemon=True,
            name="memory-monitor",
        )
        # Publish only a successfully started thread. If start() raises, the
        # previous None/dead registration remains retryable.
        candidate.start()
        _memory_monitor_thread = candidate
        return candidate


def _count_scalar(conn, sql: str) -> int:
    try:
        row = conn.execute(sql).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except sqlite3.OperationalError:
        return 0


@app.route("/admin/server-stats", methods=["GET"])
@require_role("admin")
def admin_server_stats():
    from tts_cache import cache as tts_cache

    # Sample the sibling process before opening/using any SQLite connection in
    # this view; a one-second local network timeout must never extend a DB lock.
    refresh_stats = _refresh_runtime_stats()
    news_db = _path_size(NEWS_DB)
    app_db = _path_size(os.path.join(DATA_DIR, "raynews.db"))
    image_cache_db = _path_size(os.path.join(DATA_DIR, "image_cache", "cache.db"))
    avatars = _dir_size(os.path.join(DATA_DIR, "avatars"))
    misc = sum(_path_size(os.path.join(DATA_DIR, name))
               for name in ("news.json", "fetcher_state.json", "raynews_secret"))
    cache = cache_stats()
    image_cache_files = int(cache.get("used_bytes") or 0)
    data_dir_total = news_db + app_db + image_cache_db + image_cache_files + avatars + misc

    try:
        du = shutil.disk_usage(DATA_DIR)
        disk = {"total": du.total, "used": du.used, "free": du.free}
    except OSError:
        disk = {"total": None, "used": None, "free": None}

    articles = cached_images = 0
    news_conn = _get_news_db()
    if news_conn is not None:
        articles = _count_scalar(news_conn, "SELECT COUNT(*) FROM articles")
    cached_images = int(cache.get("count") or 0)

    try:
        favorites = _count_scalar(get_db(), "SELECT COUNT(*) FROM favorites")
    except Exception:
        favorites = 0
    try:
        users = count_users()
    except Exception:
        users = 0

    return jsonify({
        "storage": {
            "news_db": news_db,
            "app_db": app_db,
            "image_cache_db": image_cache_db,
            "image_cache_files": image_cache_files,
            "avatars": avatars,
            "misc": misc,
            "data_dir_total": data_dir_total,
        },
        "disk": disk,
        "image_cache": cache,
        "tts_cache": tts_cache.stats(),
        "counts": {
            "articles": articles,
            "users": users,
            "favorites": favorites,
            "cached_images": cached_images,
        },
        "container": _container_resource_stats(),
        "application": {"refresh": refresh_stats},
        # Same date.today() the purge endpoint's "not after today" validation uses
        # (_parse_purge_before_date), which respects the process's TZ env var. The
        # admin UI's date picker uses this instead of the browser's own UTC/local
        # date so the two never disagree about what "today" means.
        "server_date": date.today().isoformat(),
    })


_PURGE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


_container_cpu_sample_lock = threading.Lock()
_container_cpu_sample: list[tuple[int, float] | None] = [None]
PURGE_BATCH_SIZE = 200
_purge_tasks: dict[str, dict] = {}
_purge_tasks_lock = threading.Lock()
# Terminal purge tasks stay queryable so the admin UI can still poll for a result
# after the run finishes, but the dict must not grow for the life of the process.
# Mirrors refresh_server.py's REFRESH_JOB_HISTORY_LIMIT.
PURGE_TASK_HISTORY_LIMIT = 16


def _trim_purge_tasks_locked() -> None:
    """Drop the oldest finished tasks once the history exceeds its limit.

    Callers must already hold _purge_tasks_lock. Running tasks are never evicted:
    a long purge must stay pollable no matter how many short ones ran after it.
    """
    finished = [
        (task.get("finished_at") or 0, task_id)
        for task_id, task in _purge_tasks.items()
        if task.get("status") != "running"
    ]
    excess = len(_purge_tasks) - PURGE_TASK_HISTORY_LIMIT
    if excess <= 0:
        return
    for _finished_at, task_id in sorted(finished)[:excess]:
        _purge_tasks.pop(task_id, None)


def _parse_purge_before_date(value: str) -> date | None:
    """Accept only real calendar dates up to today for destructive purges."""
    if not _PURGE_DATE_RE.fullmatch(value):
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None
    return parsed if parsed <= date.today() else None


def _purge_articles_before(before_date: str, dry_run: bool,
                           deleted_by: int | None = None) -> dict:
    """Select articles dated on/before before_date, excluding any article
    favorited by any user, and (unless dry_run) delete them plus their
    non-shared cached images."""
    conn = _get_news_db()
    if not conn:
        raise FileNotFoundError("news db not found")
    favorited = set(get_all_favorite_article_ids())
    rows = []
    skipped_invalid_dates = 0
    for row in conn.execute("SELECT id, body_html, thumb, date FROM articles WHERE date != ''").fetchall():
        try:
            article_date = datetime.strptime(str(row["date"]), "%Y-%m-%d").date()
        except ValueError:
            skipped_invalid_dates += 1
            continue
        if article_date <= datetime.strptime(before_date, "%Y-%m-%d").date():
            rows.append(row)
    matched = len(rows)
    candidates = [r for r in rows if int(r["id"]) not in favorited]
    excluded = matched - len(candidates)
    if dry_run or not candidates:
        return {"matched": matched, "to_delete": len(candidates),
                "favorites_excluded": excluded, "skipped_invalid_dates": skipped_invalid_dates, "deleted": 0}

    payloads = [(int(r["id"]), r["body_html"], r["thumb"]) for r in candidates]
    candidate_ids = {article_id for article_id, _body, _thumb in payloads}
    protected_hashes: set[str] = set()
    for row in conn.execute("SELECT id, body_html, thumb FROM articles").fetchall():
        if int(row["id"]) in candidate_ids:
            continue
        protected_hashes.update(
            _url_hash(url)
            for url, _is_cover in collect_image_urls(row["body_html"], row["thumb"], body_limit=None)
        )
    task_id = uuid.uuid4().hex
    task = {
        "task_id": task_id, "status": "running", "total": len(payloads), "processed": 0,
        "deleted": 0, "images_deleted": 0, "errors": 0, "started_at": int(time.time()),
        "favorites_excluded": excluded,
    }
    with _purge_tasks_lock:
        _purge_tasks[task_id] = task
        _trim_purge_tasks_locked()

    def _notify(final_task: dict) -> None:
        try:
            user = get_user(deleted_by) if deleted_by else None
            to_email = (user or {}).get("email") if user else _admin_email_address()
            api_key = os.environ.get("RESEND_API_KEY", "")
            if not api_key or not to_email:
                print("[purge] completion email not configured")
                return
            elapsed = max(0, int(final_task["finished_at"] - final_task["started_at"]))
            send_email(api_key, to_email, f"RayNews 清理任务{final_task['status']}",
                       email_templates.cleanup(final_task, elapsed),
                       idempotency_key=f"purge-{task_id}")
        except Exception as exc:
            print(f"[purge] completion email failed: {exc}")

    def _run_purge():
        cache_conn = None
        try:
            cache_conn = open_cache_connection()
            cache_conn.execute("PRAGMA busy_timeout = 5000")
            for start in range(0, len(payloads), PURGE_BATCH_SIZE):
                batch = payloads[start:start + PURGE_BATCH_SIZE]
                result = _delete_article_ids(
                    [article_id for article_id, _body, _thumb in batch], deleted_by=deleted_by,
                    maintain_image_cache=False, cleanup_sources=False,
                )
                deleted_images = 0
                with cache_mutation_guard():
                    for article_id, body_html, thumb in batch:
                        try:
                            deleted_images += evict_article_images(
                                body_html, thumb, article_id,
                                protected_hashes=protected_hashes, conn=cache_conn,
                            )
                        except Exception as exc:
                            with _purge_tasks_lock:
                                task["errors"] += 1
                            print(f"[purge] image eviction failed for {article_id}: {exc}")
                    cache_conn.commit()
                with _purge_tasks_lock:
                    task["processed"] += len(batch)
                    task["deleted"] += result.get("deleted", 0)
                    task["images_deleted"] += deleted_images
                time.sleep(0.02)
            with cache_mutation_guard():
                orphaned = evict_unreferenced_images(protected_hashes, conn=cache_conn)
                cache_conn.commit()
            # Every per-batch _delete_article_ids() call above ran with
            # cleanup_sources=False, so the stale-source sweep the batches skipped
            # happens once here. _get_news_db() must be called from *this* thread:
            # it returns a thread-local connection, and reusing the requesting
            # thread's connection would drive one sqlite3 connection from two
            # threads at once — the exact hazard the per-thread design removes.
            purge_conn = _get_news_db()
            if purge_conn is not None:
                cleanup_stale_source_categories(purge_conn)
                purge_conn.commit()
            with _purge_tasks_lock:
                task["images_deleted"] += orphaned
                task["status"] = "completed" if not task["errors"] else "completed_with_errors"
        except Exception:
            app.logger.exception("Image purge failed")
            with _purge_tasks_lock:
                task["status"] = "failed"
                task["errors"] += 1
                task["error"] = "purge failed"
        finally:
            if cache_conn:
                cache_conn.close()
            with _purge_tasks_lock:
                task["finished_at"] = int(time.time())
                final_task = dict(task)
            _notify(final_task)

    threading.Thread(target=_run_purge, daemon=True, name=f"article-purge-{task_id[:8]}").start()

    return {"matched": matched, "favorites_excluded": excluded, "to_delete": len(payloads),
            "deleted": 0, "task_id": task_id, "status": "running"}


@app.route("/admin/articles/purge", methods=["POST"])
@require_role("admin")
def admin_purge_articles():
    data = request.get_json(silent=True) or {}
    before_date = str(data.get("before_date") or "").strip()
    if _parse_purge_before_date(before_date) is None:
        return jsonify({"error": "before_date must be a real YYYY-MM-DD date not later than today"}), 400
    dry_run = bool(data.get("dry_run"))
    if not dry_run:
        with _purge_tasks_lock:
            if any(task.get("status") == "running" for task in _purge_tasks.values()):
                return jsonify({"error": "another purge task is already running"}), 409
    try:
        result = _purge_articles_before(before_date, dry_run, deleted_by=g.user_id)
    except FileNotFoundError:
        return jsonify({"error": "news db not found"}), 404
    return jsonify({"ok": True, "before_date": before_date, "dry_run": dry_run, **result})


@app.route("/admin/articles/purge/<task_id>", methods=["GET"])
@require_role("admin")
def admin_purge_status(task_id):
    with _purge_tasks_lock:
        task = _purge_tasks.get(task_id)
        return jsonify(dict(task)) if task else (jsonify({"error": "purge task not found"}), 404)


@app.route("/sources", methods=["PUT"])
@require_role("admin")
def save_source():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    data = request.get_json(silent=True) or {}
    source = (data.get("source") or "").strip()
    category = (data.get("category") or "").strip()
    label = (data.get("label") or "").strip()
    if not source:
        return jsonify({"error": "source required"}), 400
    if not valid_category(conn, category):
        return jsonify({"error": "invalid category"}), 400
    if not label:
        return jsonify({"error": "label required"}), 400
    label = clamp_weighted(label, 20)
    try:
        target_source = find_merge_target(conn, source, label)
        if target_source:
            target = merge_source(conn, source, target_source)
            return jsonify({
                **target,
                "merged": True,
                "merged_from": source,
                "target_source": target_source,
            })
        row = update_source_category(
            conn, source, category, label, status="manual", reason="user edited",
        )
        return jsonify(row)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route("/sources/classify", methods=["POST"])
@require_role("admin")
def classify_sources():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    # Source labels are site-wide, so they are produced with the server API —
    # never with whichever admin happened to click. See
    # _get_source_classification_users().
    configs = _get_source_classification_users()
    if not configs:
        return jsonify({"error": "请先在 管理员设置 → 服务端 API 配置并启用服务端 API"}), 400

    data = request.get_json(silent=True) or {}
    limit = min(max(int(data.get("limit", 50) or 50), 1), 100)
    force = bool(data.get("force"))
    return jsonify(_classify_source_batch(configs[0], limit, force))


@app.route("/sources/reinitialize", methods=["POST"])
@require_role("admin")
def reinitialize_sources():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    data = request.get_json(silent=True) or {}
    preserve_manual = data.get("preserve_manual", True) is not False
    if preserve_manual:
        conn.execute("DELETE FROM source_categories WHERE status != 'manual'")
    else:
        conn.execute("DELETE FROM source_categories")
        conn.execute("DELETE FROM source_aliases")
        conn.execute("DELETE FROM user_source_categories")
        conn.execute("DELETE FROM user_source_aliases")
    ensure_article_sources(conn)
    cleanup_stale_source_categories(conn)
    conn.commit()
    count = conn.execute("SELECT COUNT(*) AS c FROM source_categories").fetchone()["c"]
    return jsonify({"ok": True, "sources": count, "preserve_manual": preserve_manual})


@app.route("/sources/classify-job", methods=["POST"])
@require_role("admin")
def classify_sources_job():
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    configs = _get_source_classification_users()
    if not configs:
        return jsonify({"error": "请先在 管理员设置 → 服务端 API 配置并启用服务端 API"}), 400
    config = configs[0]

    data = request.get_json(silent=True) or {}
    force = bool(data.get("force"))
    with _source_classify_jobs_lock:
        for job in _source_classify_jobs.values():
            if job.get("user_id") == g.user_id and job.get("status") in ("queued", "running"):
                return jsonify({"job_id": job["job_id"], "status": job["status"]}), 202
        job_id = uuid.uuid4().hex
        _source_classify_jobs[job_id] = {
            "job_id": job_id,
            "user_id": g.user_id,
            "status": "queued",
            "force": force,
            "created_at": time.time(),
            "updated_at": time.time(),
            "processed": 0,
            "failed": 0,
            "remaining": 0,
            "error": "",
        }
    threading.Thread(
        target=_run_source_classify_job,
        args=(job_id, g.user_id, config, force),
        daemon=True,
    ).start()
    return jsonify({"job_id": job_id, "status": "queued"}), 202


@app.route("/sources/classify-job/<job_id>", methods=["GET"])
@require_role("admin")
def classify_sources_job_status(job_id):
    with _source_classify_jobs_lock:
        job = _source_classify_jobs.get(job_id)
        if not job or job.get("user_id") != g.user_id:
            return jsonify({"error": "job not found"}), 404
        safe = {k: v for k, v in job.items() if k != "user_id"}
    return jsonify(safe)


def _telegram_channel_and_base() -> tuple[str, str]:
    """Resolve (channel, base_url) from TELEGRAM_CHANNEL_URL if set,
    otherwise fall back to legacy TELEGRAM_CHANNEL + hardcoded t.me domain."""
    channel_url = (os.environ.get("TELEGRAM_CHANNEL_URL") or "").strip()
    if channel_url:
        parsed = urlsplit(channel_url)
        path_parts = [p for p in parsed.path.split("/") if p]
        channel = path_parts[-1] if path_parts else ""
        return channel, f"{parsed.scheme}://{parsed.netloc}"
    channel = (os.environ.get("TELEGRAM_CHANNEL") or "").strip().lstrip("@")
    return channel, "https://t.me"


def _fetch_telegram_message_content(article_id: int) -> str:
    """Fetch the original Telegram message body for historical source repair."""
    channel, base_url = _telegram_channel_and_base()
    if not channel or channel == "your_channel":
        return ""
    url = f"{base_url}/{channel}/{article_id}?embed=1&mode=tme"
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36"
                )
            },
            timeout=TELEGRAM_EMBED_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
    except Exception as exc:
        print(f"telegram source lookup failed for {article_id}: {exc}")
        return ""

    soup = BeautifulSoup(resp.text, "html.parser")
    text_el = soup.select_one(".tgme_widget_message_text.js-message_text")
    if not text_el:
        text_el = soup.select_one(".tgme_widget_message_text")
    return text_el.decode_contents() if text_el else ""


_source_identity_idle = None
_source_redetect_jobs = {}
_source_redetect_jobs_lock = threading.Lock()
SOURCE_REDETECT_RETRY_SECONDS = 900


def _parse_source_redetect_options(data: dict) -> tuple[int, int, bool]:
    try:
        limit = min(max(int(data.get("limit", 2000) or 2000), 1), 10000)
    except (TypeError, ValueError):
        limit = 2000
    try:
        network_limit = min(max(int(data.get("network_limit", 1000) or 1000), 0), limit)
    except (TypeError, ValueError):
        network_limit = min(1000, limit)
    force_telegram = bool(data.get("force_telegram"))
    return limit, network_limit, force_telegram


def _cleanup_source_redetect_jobs():
    cutoff = time.time() - 7200
    with _source_redetect_jobs_lock:
        old_ids = [
            job_id for job_id, job in _source_redetect_jobs.items()
            if job.get("updated_at", job.get("created_at", 0)) < cutoff
        ]
        for job_id in old_ids:
            _source_redetect_jobs.pop(job_id, None)


def _update_source_redetect_job(job_id: str, **updates):
    updates["updated_at"] = time.time()
    with _source_redetect_jobs_lock:
        if job_id in _source_redetect_jobs:
            _source_redetect_jobs[job_id].update(updates)


def _reliable_source_detection(group: str | None, domain: str | None,
                               feed_source: str) -> tuple[str | None, str]:
    """Ignore the channel fallback returned when no publisher was identified."""
    from fetcher import detect_feed_source
    group = (group or "").strip()
    domain = (domain or "").strip()
    if domain or (group and group != detect_feed_source(channel=feed_source)):
        return group or None, domain
    return None, ""


def _classified_source_lookup(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    """Reuse the same historical evidence as new article ingestion."""
    from fetcher import classified_source_history
    try:
        return classified_source_history(conn)
    except sqlite3.OperationalError:
        # A standalone legacy database may not have category metadata yet.
        return {}, {}


def _classified_source_keys(conn: sqlite3.Connection) -> set[str]:
    """Exact classified source identities; display labels are not identities."""
    try:
        return {
            row[0].casefold() for row in conn.execute(
                "SELECT source FROM source_categories WHERE status IN ('manual', 'classified')"
            )
        }
    except sqlite3.OperationalError:
        return set()


def _detect_source_for_redetect(conn: sqlite3.Connection, content: str,
                                preview_url: str, feed_source: str,
                                lookup: tuple[dict[str, str], dict[str, str]] | None = None,
                                ) -> tuple[str | None, str, bool]:
    """Prefer an already classified footer link over positional link guesses."""
    from fetcher import detect_group_source, source_from_classified_history

    learned = source_from_classified_history(
        content, lookup if lookup is not None else _classified_source_lookup(conn)
    )
    if learned:
        return learned[0], learned[1], True
    group, domain = detect_group_source(content, preview_url, feed_source)
    group, domain = _reliable_source_detection(group, domain, feed_source)
    return group, domain, False


def _redetect_article_sources_work(limit: int, network_limit: int, force_telegram: bool,
                                   job_id: str | None = None,
                                   pending_only: bool = False) -> dict:
    if not os.path.exists(NEWS_DB):
        raise FileNotFoundError("news db not found")
    conn = sqlite3.connect(NEWS_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    ensure_article_source_columns(conn)
    global _source_identity_idle
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_maintenance_state'").fetchone():
        init_source_categories(conn)
    generation = conn.execute("SELECT generation FROM source_maintenance_state WHERE id=1").fetchone()[0]
    if pending_only and _source_identity_idle and _source_identity_idle[:2] == (NEWS_DB, generation) and time.time() < _source_identity_idle[2]:
        conn.close()
        return {"checked": 0, "updated": 0, "skipped": 0, "telegram_checked": 0, "telegram_hits": 0, "deleted_sources": 0, "changes": []}
    classified_lookup = _classified_source_lookup(conn)
    classified_keys = _classified_source_keys(conn)
    rows = conn.execute(
        """
        SELECT id, title, source, feed_source, group_source, publisher_domain,
               source_detection_version, origin_source, body_html, summary, telegraph_url
        FROM articles
        WHERE (? = 0 OR (source_detection_version < 1
               AND source_detection_last_attempt_at <= ?
               AND NOT EXISTS (SELECT 1 FROM source_categories sc
                   WHERE sc.source = COALESCE(NULLIF(articles.group_source, ''), articles.source)
                   AND sc.status IN ('manual', 'classified'))))
        ORDER BY source_detection_last_attempt_at ASC, timestamp DESC
        LIMIT ?
        """,
        (1 if pending_only else 0, int(time.time()) - SOURCE_REDETECT_RETRY_SECONDS, limit),
    ).fetchall()
    if pending_only and not rows:
        next_attempt = conn.execute(
            "SELECT MIN(source_detection_last_attempt_at + ?), COUNT(*) FROM articles WHERE source_detection_version < 1 "
            "AND NOT EXISTS (SELECT 1 FROM source_categories sc "
            "WHERE sc.source=COALESCE(NULLIF(articles.group_source,''),articles.source) "
            "AND sc.status IN ('manual','classified'))", (SOURCE_REDETECT_RETRY_SECONDS,)
        ).fetchone()
        _source_identity_idle = (NEWS_DB, generation, min(next_attempt[0] or time.time()+1800, time.time()+1800), next_attempt[1])
    changed = []
    skipped = 0
    telegram_checked = 0
    telegram_hits = 0
    checked = 0
    def update_progress():
        if job_id and (checked % 20 == 0 or checked == len(rows)):
            _update_source_redetect_job(
                job_id,
                checked=checked,
                updated=len(changed),
                skipped=skipped,
                telegram_checked=telegram_checked,
                telegram_hits=telegram_hits,
            )

    for row in rows:
        checked += 1
        current_group = (row["group_source"] or row["source"] or "").strip()
        # Existing manual/automatic classifications are training data, not
        # candidates for migration. Do not touch their article identity.
        if current_group.casefold() in classified_keys:
            skipped += 1
            update_progress()
            continue
        content = row["body_html"] or row["summary"] or row["title"] or ""
        detected_group, detected_domain, detected_classified = _detect_source_for_redetect(
            conn, content, row["telegraph_url"], row["feed_source"] or "", classified_lookup
        )
        fetched_telegram = False
        is_telegraph = bool(row["telegraph_url"])
        should_fetch_telegram = (
            telegram_checked < network_limit
            and (force_telegram or (not detected_classified and (
                is_telegraph or not detected_domain or not detected_group
            )))
        )
        if should_fetch_telegram:
            fetched_telegram = True
            telegram_checked += 1
            telegram_content = _fetch_telegram_message_content(row["id"])
            if telegram_content:
                fetched_group, fetched_domain, fetched_classified = _detect_source_for_redetect(
                    conn, telegram_content, row["telegraph_url"], row["feed_source"] or "",
                    classified_lookup,
                )
                if fetched_group and (
                    (fetched_classified and not detected_classified)
                    or (not detected_classified and (fetched_domain or not detected_group))
                ):
                    detected_group, detected_domain, detected_classified = (
                        fetched_group, fetched_domain, fetched_classified
                    )
                if fetched_group:
                    telegram_hits += 1
        current_feed = (row["feed_source"] or row["source"] or "").strip()
        current_origin = (row["origin_source"] or "").strip()
        if not detected_group and not detected_domain:
            # Keep the row pending: a later fetch may provide the missing via line.
            # A quota skip is not a failed attempt. Leave its timestamp at zero
            # so it gets the next run's network slots before attempted rows.
            if pending_only and fetched_telegram:
                conn.execute(
                    "UPDATE articles SET source_detection_last_attempt_at = ? WHERE id = ?",
                    (int(time.time()), row["id"]),
                )
                conn.commit()
            skipped += 1
            update_progress()
            continue
        next_group = detected_group or current_group or current_feed
        stored_domain = (row["publisher_domain"] or "").strip()
        # Older WeChat detections stored qq.com after collapsing mp.weixin.qq.com.
        # An explicit attribution is stronger evidence than that legacy domain.
        effective_domain = detected_domain if detected_classified else detected_domain or (
            "" if stored_domain == "qq.com" and detected_group else stored_domain
        )
        if effective_domain and not detected_classified:
            next_group = publisher_source_for_domain(conn, effective_domain) or next_group
        next_origin = next_group or current_origin
        conn.execute(
            "UPDATE articles SET source = ?, group_source = ?, publisher_domain = ?, "
            "origin_source = ?, source_detection_version = 1 WHERE id = ?",
            (next_group, next_group, effective_domain,
             next_origin, row["id"]),
        )
        conn.commit()
        if next_group != current_group or effective_domain != row["publisher_domain"]:
            changed.append({
                "id": row["id"], "title": row["title"],
                "from": current_group, "to": next_group,
                "origin_from": current_origin, "origin_to": next_origin,
            })
        else:
            skipped += 1
        update_progress()
    deleted_sources = 0
    if changed:
        maintenance = maintain_source_categories(conn, force=False)
        deleted_sources = maintenance.get("deleted", 0)
    conn.commit()
    conn.close()
    return {
        "checked": len(rows),
        "updated": len(changed),
        "skipped": skipped,
        "telegram_checked": telegram_checked,
        "telegram_hits": telegram_hits,
        "deleted_sources": deleted_sources,
        "changes": changed[:100],
    }


def _run_source_redetect_job(job_id: str, limit: int, network_limit: int, force_telegram: bool):
    _update_source_redetect_job(job_id, status="running")
    try:
        result = _redetect_article_sources_work(limit, network_limit, force_telegram, job_id)
        _update_source_redetect_job(job_id, status="completed", **result)
    except Exception:
        app.logger.exception("Source redetection job failed")
        _update_source_redetect_job(job_id, status="failed", error="redetection failed")


_source_identity_backfill_lock = threading.Lock()


def _migrate_unambiguous_manual_source_settings(conn: sqlite3.Connection) -> int:
    """Move legacy channel settings only when that channel resolves to one publisher."""
    rows = conn.execute(
        "SELECT source, category, label, status FROM source_categories "
        "WHERE status = 'manual'"
    ).fetchall()
    migrated = 0
    for row in rows:
        # A manual setting can move as soon as this feed has finished detection;
        # unrelated feeds may legitimately retain retryable articles indefinitely.
        unfinished = conn.execute(
            "SELECT 1 FROM articles WHERE feed_source = ? "
            "AND source_detection_version < 1 "
            "AND NOT EXISTS (SELECT 1 FROM source_categories sc "
            "WHERE sc.source = COALESCE(NULLIF(articles.group_source, ''), articles.source) "
            "AND sc.status IN ('manual', 'classified')) LIMIT 1", (row["source"],)
        ).fetchone()
        if unfinished:
            continue
        targets = conn.execute(
            "SELECT group_source, COUNT(*) AS n FROM articles "
            "WHERE feed_source = ? AND TRIM(group_source) != '' "
            "GROUP BY group_source ORDER BY n DESC",
            (row["source"],),
        ).fetchall()
        if len(targets) != 1 or targets[0]["group_source"] == row["source"]:
            continue
        target = targets[0]["group_source"]
        current = conn.execute(
            "SELECT status FROM source_categories WHERE source = ?", (target,)
        ).fetchone()
        if current and current["status"] == "manual":
            continue
        conn.execute(
            "INSERT INTO source_categories (source, category, label, status, reason) "
            "VALUES (?, ?, ?, 'manual', 'migrated from legacy feed label') "
            "ON CONFLICT(source) DO UPDATE SET category=excluded.category, "
            "label=excluded.label, status='manual', reason=excluded.reason",
            (target, row["category"], row["label"]),
        )
        migrated += 1
    conn.commit()
    return migrated


def _run_source_identity_backfill_once() -> tuple[dict, int, int]:
    result = _redetect_article_sources_work(
        limit=100, network_limit=10, force_telegram=False, pending_only=True
    )
    conn = _get_news_db()
    if not conn:
        return result, 0, 0
    state = conn.execute("SELECT generation, manual_generation FROM source_maintenance_state WHERE id=1").fetchone()
    if not result.get("checked") and state and state[0] == state[1]:
        remaining = _source_identity_idle[3] if _source_identity_idle and _source_identity_idle[:2] == (NEWS_DB, state[0]) else 0
        return result, remaining, 0
    migration_generation = state[0] if state else 0
    remaining = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE source_detection_version < 1 "
        "AND NOT EXISTS (SELECT 1 FROM source_categories sc "
        "WHERE sc.source = COALESCE(NULLIF(articles.group_source, ''), articles.source) "
        "AND sc.status IN ('manual', 'classified'))"
    ).fetchone()[0]
    migrated = _migrate_unambiguous_manual_source_settings(conn)
    conn.execute("UPDATE source_maintenance_state SET manual_generation=? WHERE id=1", (migration_generation,))
    conn.commit()
    return result, remaining, migrated


def _source_identity_backfill_loop():
    """Automatically finish old article source migration in short, resumable batches."""
    time.sleep(15)
    while True:
        if not os.path.exists(NEWS_DB):
            time.sleep(30)
            continue
        if not _source_identity_backfill_lock.acquire(blocking=False):
            time.sleep(2)
            continue
        try:
            result, remaining, migrated = _run_source_identity_backfill_once()
            if migrated:
                print(f"[source-migration] preserved {migrated} unambiguous manual label(s)")
            if result.get("checked") or result.get("updated"):
                print(
                    f"[source-migration] checked {result['checked']}, updated {result['updated']}, "
                    f"remaining {remaining}"
                )
            pause = 2 if remaining and result.get("checked") else 60
        except Exception:
            app.logger.exception("Automatic source identity migration failed")
            pause = 30
        finally:
            _source_identity_backfill_lock.release()
        time.sleep(pause)


@app.route("/sources/redetect", methods=["POST"])
@require_role("admin")
def redetect_article_sources():
    if not os.path.exists(NEWS_DB):
        return jsonify({"error": "news db not found"}), 404
    data = request.get_json(silent=True) or {}
    limit, network_limit, force_telegram = _parse_source_redetect_options(data)
    _cleanup_source_redetect_jobs()
    with _source_redetect_jobs_lock:
        for job in _source_redetect_jobs.values():
            if job.get("user_id") == g.user_id and job.get("status") in ("queued", "running"):
                return jsonify({"job_id": job["job_id"], "status": job["status"]}), 202
        job_id = uuid.uuid4().hex
        _source_redetect_jobs[job_id] = {
            "job_id": job_id,
            "user_id": g.user_id,
            "status": "queued",
            "created_at": time.time(),
            "updated_at": time.time(),
            "limit": limit,
            "network_limit": network_limit,
            "checked": 0,
            "updated": 0,
            "skipped": 0,
            "telegram_checked": 0,
            "telegram_hits": 0,
            "deleted_sources": 0,
            "error": "",
        }
    threading.Thread(
        target=_run_source_redetect_job,
        args=(job_id, limit, network_limit, force_telegram),
        daemon=True,
    ).start()
    return jsonify({"job_id": job_id, "status": "queued"}), 202


@app.route("/sources/redetect/<job_id>", methods=["GET"])
@require_role("admin")
def source_redetect_status(job_id):
    with _source_redetect_jobs_lock:
        job = _source_redetect_jobs.get(job_id)
        if not job or job.get("user_id") != g.user_id:
            return jsonify({"error": "job not found"}), 404
        safe = {k: v for k, v in job.items() if k != "user_id"}
    return jsonify(safe)


@app.route("/sources/redetect-single", methods=["POST"])
@require_role("admin")
def redetect_single_source():
    """Re-detect source for all articles matching a given source name."""
    conn = _get_news_db()
    if not conn:
        return jsonify({"error": "news db not found"}), 404
    data = request.get_json(silent=True) or {}
    source = (data.get("source") or "").strip()
    if not source:
        return jsonify({"error": "source required"}), 400

    rows = conn.execute(
        "SELECT id, title, source, feed_source, group_source, publisher_domain, origin_source, body_html, summary, telegraph_url "
        "FROM articles "
        "WHERE COALESCE(NULLIF(group_source, ''), source) = ? "
        "ORDER BY timestamp DESC",
        (source,),
    ).fetchall()

    classified_lookup = _classified_source_lookup(conn)
    classified_keys = _classified_source_keys(conn)
    changed = []
    for row in rows:
        current_group = (row["group_source"] or row["source"] or "").strip()
        if current_group.casefold() in classified_keys:
            continue
        content = row["body_html"] or row["summary"] or row["title"] or ""
        detected_group, detected_domain, detected_classified = _detect_source_for_redetect(
            conn, content, row["telegraph_url"], row["feed_source"] or "", classified_lookup
        )
        if not detected_classified and not detected_domain:
            tg_content = _fetch_telegram_message_content(row["id"])
            if tg_content:
                fetched_group, fetched_domain, fetched_classified = _detect_source_for_redetect(
                    conn, tg_content, row["telegraph_url"], row["feed_source"] or "",
                    classified_lookup,
                )
                if fetched_group and (fetched_classified or fetched_domain or not detected_group):
                    detected_group, detected_domain, detected_classified = (
                        fetched_group, fetched_domain, fetched_classified
                    )
        current_origin = (row["origin_source"] or "").strip()
        if (not detected_group and not detected_domain
                and (not row["publisher_domain"] or row["publisher_domain"] == "qq.com")):
            continue
        next_group = detected_group or current_group
        stored_domain = (row["publisher_domain"] or "").strip()
        effective_domain = detected_domain if detected_classified else detected_domain or (
            "" if stored_domain == "qq.com" and detected_group else stored_domain
        )
        if effective_domain and not detected_classified:
            next_group = publisher_source_for_domain(conn, effective_domain) or next_group
        next_origin = next_group or current_origin
        if next_group == current_group and effective_domain == (row["publisher_domain"] or ""):
            continue
        conn.execute(
            "UPDATE articles SET source = ?, group_source = ?, publisher_domain = ?, "
            "origin_source = ?, source_detection_version = 1 WHERE id = ?",
            (next_group, next_group, effective_domain, next_origin, row["id"]),
        )
        changed.append({
            "id": row["id"],
            "title": row["title"],
            "from": current_group,
            "to": next_group,
            "origin_from": current_origin,
            "origin_to": next_origin,
        })

    ensure_article_sources(conn)
    cleanup_stale_source_categories(conn)
    conn.commit()
    return jsonify({"ok": True, "checked": len(rows), "updated": len(changed), "changes": changed[:50]})


# ─── Settings Routes ────────────────────────────────────────

def _settings_response(settings):
    settings = settings or {}
    nc = settings.get("notification_config", "{}")
    if isinstance(nc, str):
        try:
            nc = json.loads(nc)
        except (ValueError, TypeError):
            nc = {}
    return {**{key: bool(settings.get(key)) for key in PREFERENCES},
            "daily_summary_enabled": bool(settings.get("daily_summary_enabled")),
            "daily_summary_inapp_enabled": bool(settings.get("daily_summary_inapp_enabled", 1)),
            "theme_preference": settings.get("theme_preference", "system"),
            "notification_config": nc, "access": ai_access(g.user_id)}


@app.route("/settings", methods=["GET"])
@require_role("user", "admin")
def get_settings():
    response = jsonify(_settings_response(get_user_settings(g.user_id)))
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _ai_denied():
    return jsonify({"code": "AI_PERMISSION_DENIED", "error": "无权限，请联系管理员"}), 403


@app.route("/settings", methods=["PUT"])
@require_role("user", "admin")
def update_settings():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "invalid settings"}), 400
    allowed = set(PREFERENCES) | {"daily_summary_enabled", "daily_summary_inapp_enabled", "theme_preference", "notification_config"}
    if set(data) - allowed:
        return jsonify({"error": "不支持的设置项"}), 400
    grants = ai_permissions(g.user_id)
    for key, value in data.items():
        if key in PREFERENCES or key in {"daily_summary_enabled", "daily_summary_inapp_enabled"}:
            if type(value) not in (bool, int) or value not in (0, 1):
                return jsonify({"error": "开关值必须为布尔值"}), 400
        if key in PREFERENCES and value:
            if not grants[PREFERENCES[key]]:
                return _ai_denied()
            if key == "view_tts":
                from tts_service import configured
                if not configured():
                    return jsonify({"code": "AI_SERVICE_UNAVAILABLE", "error": "语音服务暂未开放"}), 409
    if "theme_preference" in data and data["theme_preference"] not in {"system", "light", "dark"}:
        return jsonify({"error": "invalid theme"}), 400
    stored = get_user_settings(g.user_id) or {}
    nc = data.get("notification_config", stored.get("notification_config", "{}"))
    if isinstance(nc, str):
        try:
            nc = json.loads(nc)
        except ValueError:
            return jsonify({"error": "invalid notification configuration"}), 400
    if not isinstance(nc, dict):
        return jsonify({"error": "invalid notification configuration"}), 400
    address = _resend_to_email(nc)
    if data.get("daily_summary_enabled", stored.get("daily_summary_enabled")) and not address:
        return jsonify({"error": "开启邮件推送前请先填写接收邮箱"}), 400
    if address and not is_valid_email(address):
        return jsonify({"error": "接收邮箱格式不正确"}), 400
    if "notification_config" in data:
        data["notification_config"] = json.dumps(nc)
    # Serialize grant checks and preference writes with administrator revocation.
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        current = ai_permissions(g.user_id)
        if any(value and key in PREFERENCES and not current[PREFERENCES[key]] for key, value in data.items()):
            db.rollback()
            return _ai_denied()
        settings = set_user_settings(g.user_id, **data)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return jsonify(_settings_response(settings))


@app.route("/auth/users/<int:user_id>/ai-permissions", methods=["PUT"])
@require_role("admin")
def admin_ai_permissions(user_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data or set(data) - set(SERVICES) or any(type(v) is not bool for v in data.values()):
        return jsonify({"error": "权限必须为五项服务的布尔值"}), 400
    try:
        return jsonify({"permissions": set_permissions(user_id, data)})
    except KeyError:
        return jsonify({"error": "user not found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/admin/ai-generation", methods=["GET", "PUT"])
@require_role("admin")
def admin_ai_generation():
    if request.method == "PUT":
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or set(data) - set(GENERATION_FLAGS) or any(type(v) not in (bool, int) or v not in (0, 1) for v in data.values()):
            return jsonify({"error": "invalid generation settings"}), 400
        merged = {**generation_settings(), **{key: bool(value) for key, value in data.items()}}
        set_app_state("ai_generation", json.dumps(merged))
    return jsonify(generation_settings())


@app.route("/settings/test-notification", methods=["POST"])
@require_role("user", "admin")
def test_notification():
    """Send a test email via Resend API using configured server email settings."""
    settings = get_user_settings(g.user_id) or {}

    nc = settings.get("notification_config", "{}")
    if isinstance(nc, str):
        try:
            nc = json.loads(nc)
        except (json.JSONDecodeError, TypeError):
            nc = {}

    # Always use RESEND_API_KEY from environment
    api_key = os.environ.get("RESEND_API_KEY", "")
    to_email = _resend_to_email(nc)

    if not api_key:
        return jsonify({"error": "RESEND_API_KEY not set in server environment. Contact admin."}), 400
    if not to_email:
        return jsonify({"error": "notification not configured. Set recipient email in Settings."}), 400
    if not is_valid_email(to_email):
        return jsonify({"error": "接收邮箱格式不正确"}), 400
    if not os.environ.get("RAYNEWS_FROM_EMAIL", "").strip():
        return jsonify({"error": "服务器未配置发件人 RAYNEWS_FROM_EMAIL"}), 400

    try:
        from notifier import send_email
        from_email = os.environ.get("RAYNEWS_FROM_EMAIL") or ""
        result = send_email(api_key, to_email,
                            "RayNews 测试通知",
                            email_templates.test_message(),
                            from_email=from_email)
        return jsonify({"ok": True, "id": result.get("id", "")})
    except Exception:
        app.logger.exception("Notification test send failed")
        return jsonify({"error": "notification send failed"}), 502


# ─── Health (unused section divider) ────────────────────────

# ─── Authenticated Refresh ────────────────────────────────

@app.route("/auth/refresh", methods=["POST"])
@require_role("user", "admin")
def protected_refresh():
    """Start a fetcher refresh job. Requires an authenticated user or admin."""
    import requests as http_req
    try:
        resp = http_req.post("http://127.0.0.1:8081/refresh", timeout=5)
        payload = resp.json()
        return jsonify(payload), resp.status_code
    except (http_req.RequestException, ValueError):
        app.logger.exception("Refresh service request failed")
        return jsonify({"error": "refresh service unavailable"}), 502
    except Exception:
        app.logger.exception("Unexpected refresh request failure")
        return jsonify({"error": "internal server error"}), 500


@app.route("/auth/refresh/status", methods=["GET"])
@require_role("user", "admin")
def protected_refresh_status():
    """Return the current fetcher refresh job status."""
    import requests as http_req
    try:
        job_id = (request.args.get("job_id") or "").strip()
        if job_id:
            resp = http_req.get(
                "http://127.0.0.1:8081/refresh/status",
                params={"job_id": job_id},
                timeout=5,
            )
        else:
            resp = http_req.get("http://127.0.0.1:8081/refresh/status", timeout=5)
        payload = resp.json()
        return jsonify(payload), resp.status_code
    except (http_req.RequestException, ValueError):
        app.logger.exception("Refresh status request failed")
        return jsonify({"error": "refresh service unavailable"}), 502
    except Exception:
        app.logger.exception("Unexpected refresh status failure")
        return jsonify({"error": "internal server error"}), 500


# ─── Health ───────────────────────────────────────────────────

@app.route("/auth/health", methods=["GET"])
def health():
    return jsonify({"ok": True})


@app.route("/scheduler/status", methods=["GET"])
@app.route("/admin/scheduler/status", methods=["GET"])
@require_role("admin")
def scheduler_status():
    """Return scheduler status for debugging."""
    import datetime as _dt
    now = _dt.datetime.now()
    beijing_now = _beijing_now()
    config = get_daily_summary_config()
    today_str = _daily_summary_run_date(_daily_summary_now(), config)
    today_sent = sorted(_get_daily_summary_sent_user_ids(today_str))
    return jsonify({
        "running": True,
        "server_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "beijing_time": beijing_now.strftime("%Y-%m-%d %H:%M:%S"),
        "today": today_str,
        "timezone_hint": config["timezone"],
        "daily_summary_send_time": config["generate_at"],
        "daily_summary_enabled": config["enabled"],
        "daily_summary_delivery_method": config["delivery_method"],
        "daily_summary_sent_user_ids_today": today_sent,
    })


def _tts_article(article_id):
    if not os.path.exists(NEWS_DB):
        return None
    with _news_db_conn() as conn:
        _ensure_news_schema(conn)
        row = conn.execute("SELECT * FROM articles WHERE id=?", (article_id,)).fetchone()
        if row:
            article = apply_article_source_labels(conn, [dict(row)])[0]
    if not row:
        return None
    article["title"] = source_article_title(article)
    article["source"] = article.get("group_source") or article.get("source") or ""
    return article


def _tts_result(article_id, current):
    return _public_ai_result(article_id, current)


from tts_routes import register_tts_routes
register_tts_routes(app, _tts_article, _tts_result, lambda: os.path.abspath(NEWS_DB),
                    lambda day: _get_daily_summary_global_cache(day))


# ─── Main ─────────────────────────────────────────────────────

from podcast_jobs import PodcastJobs
from podcast_routes import register_podcast_routes
from tts_service import configured as tts_configured, get_podcast_config


def _podcast_ai_configured():
    config = get_system_ai_config() or {}
    return bool(config.get("enabled") and config.get("api_key"))


def _podcast_text_service(model):
    config = get_system_ai_config() or {}
    if not (config.get("enabled") and config.get("api_key")):
        raise RuntimeError("系统 AI 未配置或未启用")
    return _digest_ai_service("Podcast", {**config, "model": model or config["model"]})


def _podcast_voice_config():
    from podcast_jobs import PodcastError
    config = get_podcast_config()
    if not tts_configured(config):
        raise PodcastError("请先配置 Podcast 语音服务")
    return config


def _check_idle_ai_recovery():
    """A paused queue cannot supply the real success needed to close an idle incident."""
    last_failure = float(get_app_state(SYSTEM_AI_LAST_FAILURE_STATE_KEY) or 0)
    last_success = float(get_app_state(SYSTEM_AI_LAST_SUCCESS_STATE_KEY) or 0)
    if (not last_failure or last_success > last_failure
            or time.time() - last_failure < DAILY_SUMMARY_RETRY_INTERVAL_SECONDS):
        return
    config = get_system_ai_config() or {}
    if not config.get("enabled") or not config.get("api_key"):
        return
    # Reuse the admin connectivity test, never a draft request. The existing
    # stability check remains the only authority for closing the incident.
    result, status = _run_ai_connection_test(config)
    if status == 200:
        _note_system_ai_success()
    else:
        _note_system_ai_failure("服务端 API 连接测试", result.get("error", "连接失败"))


def _recover_podcast_digest(day):
    """Retry only an exhausted digest needed by a paused scheduled episode, without rebroadcasting."""
    if not get_daily_summary_config()["enabled"] or not _daily_summary_generation_lock.acquire(blocking=False):
        return None
    try:
        if not (_get_daily_summary_failure(day) or {}).get("given_up"):
            return None
        if _system_ai_incident_is_active():
            return None
        if not _generate_daily_summary_global(day):
            raise RuntimeError("日报恢复失败")
        snapshot = _load_finalized_digest(day)
        if snapshot:
            _clear_daily_summary_failure(day)
        return snapshot
    finally:
        _daily_summary_generation_lock.release()


def _podcast_jobs():
    return PodcastJobs(Path(DATA_DIR) / "podcast", lambda: get_daily_summary_config()["timezone"],
                       lambda day: _load_finalized_digest(day), _podcast_text_service, _podcast_voice_config,
                       ai_unavailable=_system_ai_incident_is_active, check_recovery=_check_idle_ai_recovery,
                       recover_digest=_recover_podcast_digest, ai_configured=_podcast_ai_configured)


def _podcast_loop():
    while True:
        try:
            _podcast_jobs().tick(public_origin=public_site_origin())
        except Exception:
            app.logger.exception("Podcast scheduler failed")
        time.sleep(15)


register_podcast_routes(app, _podcast_jobs)


if __name__ == "__main__":
    get_db()  # Complete account migration before starting any jobs.
    from tts_cache import cache as tts_cache
    tts_cache.start()
    if os.path.exists(NEWS_DB) and not _init_ai_results_table():
        raise RuntimeError("AI result migration failed; refusing to start background jobs")
    _init_daily_summary_global_table()
    _init_daily_summary_sends_table()
    _init_daily_summary_failures_table()
    import threading as _th
    _th.Thread(target=ios_bindings.delivery_loop, daemon=True, name="ios-binding-mail").start()
    _th.Thread(target=_daily_summary_loop, daemon=True).start()
    _th.Thread(target=_podcast_loop, daemon=True).start()
    _th.Thread(target=_auto_summary_loop, daemon=True).start()
    _th.Thread(target=_auto_translation_loop, daemon=True).start()
    _th.Thread(target=_auto_title_process_loop, daemon=True).start()
    _th.Thread(target=_auto_source_classification_loop, daemon=True).start()
    _th.Thread(target=_source_identity_backfill_loop, daemon=True).start()
    _th.Thread(target=_pin_existing_favorite_images_on_startup, daemon=True).start()
    _start_memory_monitor_thread()
    print("[scheduler] Daily summary background thread started")
    print("[auto-summary] Background summary thread started")
    print("[auto-translate] Background translation thread started")
    print("[auto-title] Background title processing thread started")
    print("[source-classify] Background source classification thread started")
    print("[image-cache] Existing favorite image pinning thread started")
    if MEMORY_MONITOR_ENABLED:
        _announce_memory_monitor_started()
    port = int(os.environ.get("WEB_PORT", 8082))
    print(f"[web] RayNews Web Server listening on {port}")
    # threaded=True is passed explicitly for clarity, but it's already Flask's default
    # (Flask.run() does options.setdefault("threaded", True)), so it does NOT by itself
    # change concurrency — this process has always served /auth/, /ai/, /admin/ etc. on a
    # thread per request. The real cross-request stall wasn't single-threaded serving; it
    # was the process-wide shared news.db connection several of those threads drove at
    # once (a slow /ai/ or admin write interleaving with a /auth/refresh/status read on
    # the same connection/transaction). That is fixed by the per-thread connection in
    # _get_news_db() above; this flag just documents the intended serving model.
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
