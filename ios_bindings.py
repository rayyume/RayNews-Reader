"""Per-installation iOS bindings and durable, idempotent security alerts."""

from datetime import datetime, timezone
from hashlib import sha256
import logging
import os
import threading
import time
from uuid import uuid4

import email_templates
import models
import notifier
from public_urls import public_site_origin


class BindingConflict(Exception):
    """A revoked installation or a reused operation cannot create a session."""


TITLE = "你的 RayNews 账号已绑定 iOS App"
MAIL_ATTEMPTS = 4
MAIL_WINDOW = 23 * 3600
_wake = threading.Event()


def _create_binding(db, user, digest, now):
    binding_id = uuid4().hex
    db.execute(
        "INSERT INTO ios_bindings(id, user_id, installation_digest, created_at) VALUES(?,?,?,?)",
        (binding_id, user["id"], digest, now.isoformat(timespec="seconds")),
    )
    site = public_site_origin() or "此 RayNews 站点"
    message = (
        f"你于 {now:%Y-%m-%d %H:%M:%S %Z} 在 {site} 绑定了 RayNews iOS App"
        f"（设备编号 {binding_id[:8]}）。如非本人操作，请前往网站的「用户设置 → 账号 → 已绑定设备」撤销该设备。"
    )
    models.insert_notification(db, user["id"], "ios_binding", TITLE, message)
    sender = os.environ.get("RAYNEWS_FROM_EMAIL", "").strip()
    configured = bool(sender and os.environ.get("RESEND_API_KEY", "").strip())
    # Preserve the exact provider payload across retries and configuration changes.
    html = email_templates.notification(TITLE, notifier.render_notification_email_body(message))
    db.execute(
        "INSERT INTO ios_binding_mail(binding_id, recipient, sender, subject, html, status, due_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (binding_id, user["email"], sender, TITLE, html,
         "pending" if configured else "unconfigured", int(time.time()) if configured else None),
    )
    return binding_id


def bind(user, installation, operation, now):
    """Serialize successful logins. Never accept the installation secret as login proof."""
    digest = sha256(installation.encode("ascii")).hexdigest()
    db = models.get_db()
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT binding_id FROM ios_binding_operations WHERE user_id=? AND operation_id=?",
            (user["id"], operation),
        ).fetchone()
        binding = db.execute(
            "SELECT id, revoked_at FROM ios_bindings WHERE user_id=? AND installation_digest=?",
            (user["id"], digest),
        ).fetchone()
        if previous and (not binding or previous["binding_id"] != binding["id"]):
            raise BindingConflict("operation_conflict")
        if binding and binding["revoked_at"]:
            raise BindingConflict("binding_revoked")
        binding_id = binding["id"] if binding else _create_binding(db, user, digest, now)
        if not previous:
            db.execute(
                "INSERT INTO ios_binding_operations(user_id,operation_id,binding_id) VALUES(?,?,?)",
                (user["id"], operation, binding_id),
            )
        result = db.execute(
            "SELECT b.id,b.created_at,m.status AS email_status FROM ios_bindings b "
            "JOIN ios_binding_mail m ON m.binding_id=b.id WHERE b.id=?", (binding_id,),
        ).fetchone()
    if not binding and result["email_status"] == "pending":
        _wake.set()
    return dict(result)


def list_bindings(user_id):
    rows = models.get_db().execute(
        "SELECT b.id,b.created_at,m.status AS email_status FROM ios_bindings b "
        "JOIN ios_binding_mail m ON m.binding_id=b.id WHERE b.user_id=? "
        "AND b.revoked_at IS NULL ORDER BY b.rowid DESC", (user_id,),
    )
    return [dict(row) for row in rows]


def revoke(user_id, binding_id):
    db = models.get_db()
    with db:
        result = db.execute(
            "UPDATE ios_bindings SET revoked_at=COALESCE(revoked_at,?) WHERE user_id=? AND id=?",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), user_id, binding_id),
        )
    return bool(result.rowcount)


def deliver_next():
    """Lease one job at a time. A crash after sending reuses the same provider key."""
    now = int(time.time())
    db = models.get_db()
    with db:
        job = db.execute(
            "UPDATE ios_binding_mail SET due_at=?, attempts=attempts+1, "
            "first_attempt=COALESCE(first_attempt,?) WHERE binding_id=("
            "SELECT binding_id FROM ios_binding_mail WHERE due_at<=? ORDER BY due_at LIMIT 1"
            ") RETURNING *", (now + 120, now, now),
        ).fetchone()
    if not job:
        return False

    status, reason, retry = "accepted", None, None
    if job["attempts"] > MAIL_ATTEMPTS or now - job["first_attempt"] >= MAIL_WINDOW:
        status, reason = "unknown", "retry window exhausted"
    else:
        try:
            notifier.send_email(
                os.environ.get("RESEND_API_KEY", "").strip(), job["recipient"],
                job["subject"], job["html"], from_email=job["sender"],
                idempotency_key="ios-binding-" + job["binding_id"],
            )
        except notifier.EmailDeliveryRejected:
            status, reason = "failed", "provider rejected request"
        except Exception as exc:
            status, reason = "unknown", type(exc).__name__
            if job["attempts"] < MAIL_ATTEMPTS:
                retry = now + 60 * 2 ** (job["attempts"] - 1)
    with db:
        db.execute(
            "UPDATE ios_binding_mail SET status=?,last_error=?,due_at=? "
            "WHERE binding_id=? AND attempts=?",
            (status, reason, retry, job["binding_id"], job["attempts"]),
        )
    return True


def delivery_loop():
    while True:
        try:
            if deliver_next():
                continue
        except Exception:
            logging.exception("Could not process iOS binding outbox")
            models.close_db()
        _wake.wait(30)
        _wake.clear()
