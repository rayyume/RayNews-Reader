"""Exercise the public iOS contract with the real account DB and a fake mail provider."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest

import auth
import ios_bindings
import models
import notifier
import web_server


@pytest.fixture
def client(tmp_path, monkeypatch):
    models.close_db()
    monkeypatch.setattr(models, "DB_FILE", tmp_path / "users.db")
    monkeypatch.setenv("RAYNEWS_PUBLIC_URL", "https://reader.example.test")
    monkeypatch.setenv("RESEND_API_KEY", "fake-provider-key")
    monkeypatch.setenv("RAYNEWS_FROM_EMAIL", "sender@example.test")
    monkeypatch.setattr(notifier, "send_email", Mock(return_value={"id": "fake"}))
    models.create_user("reader@example.test", "local-test-password", "reader")
    try:
        yield web_server.app.test_client()
    finally:
        models.close_db()


def credentials(**updates):
    return dict({"login": "reader", "password": "local-test-password",
                 "operation_id": uuid4().hex, "installation_secret": uuid4().hex + uuid4().hex},
                **updates)


def headers(result):
    return {"Authorization": "Bearer " + result["token"]}


def test_contract_and_durable_alert(client):
    discovery = client.get("/auth/ios/capabilities")
    assert discovery.status_code == 200 and discovery.cache_control.no_store
    assert {"bind", "revoke"} <= set(discovery.json["capabilities"])
    assert discovery.json["product"] == "RayNews" and discovery.json["protocol_version"] == 1
    payload = credentials()
    response = client.post("/auth/ios/bind", json=payload, headers={"Host": "untrusted.test"})
    assert response.status_code == 200 and response.cache_control.no_store
    first = response.json
    claims = auth.decode_token(first["token"])
    assert claims["exp"] == first["expires_at"] == claims["iat"] + auth.JWT_EXPIRY
    assert claims["ios_binding"] == first["binding"]["id"]
    assert datetime.fromisoformat(first["binding"]["created_at"]).utcoffset() is not None
    assert "password" not in first["user"]
    assert first["binding"]["email_status"] == "pending"
    assert payload["installation_secret"] not in response.get_data(as_text=True)
    models.close_db()
    # Lose the first response, reconnect and retry with the same installation.
    assert client.post("/auth/ios/bind", json=payload).json["binding"] == first["binding"]
    payload.update(operation_id=uuid4().hex, login="READER@example.test")
    assert client.post("/auth/ios/bind", json=payload).json["binding"] == first["binding"]
    items = client.get("/notifications", headers=headers(first)).json["items"]
    assert len(items) == 1 and items[0]["type"] == "ios_binding"
    assert "reader.example.test" in items[0]["body"] and "untrusted.test" not in items[0]["body"]
    assert payload["installation_secret"] not in "\n".join(models.get_db().iterdump())
    notifier.send_email.assert_not_called()
    assert ios_bindings.deliver_next() and not ios_bindings.deliver_next()
    args, kwargs = notifier.send_email.call_args
    assert args[1] == "reader@example.test" and items[0]["title"] == args[2]
    assert "local-test-password" not in args[3] and first["token"] not in args[3]
    assert kwargs["idempotency_key"] == "ios-binding-" + first["binding"]["id"]
    assert client.get("/auth/ios/bindings", headers=headers(first)).json["items"][0]["email_status"] == "accepted"


def test_concurrent_retry_and_conflicts(client):
    body = credentials()

    def login(_):
        try:
            return web_server.app.test_client().post("/auth/ios/bind", json=body).json["binding"]["id"]
        finally:
            models.close_db()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(login, range(4)))) == 1
    for table in ("ios_bindings", "ios_binding_operations", "notifications", "ios_binding_mail"):
        assert models.get_db().execute("SELECT count(*) FROM " + table).fetchone()[0] == 1
    conflict = client.post("/auth/ios/bind", json=credentials(operation_id=body["operation_id"]))
    assert conflict.status_code == 409 and conflict.json["code"] == "operation_conflict"
    assert client.post("/auth/ios/bind", json={**body, "password": "wrong"}).status_code == 401


def test_revocation_is_scoped_and_permanent(client):
    payload = credentials()
    first = client.post("/auth/ios/bind", json=payload).json
    second = client.post("/auth/ios/bind", json=credentials()).json
    web = client.post("/auth/login", json=payload).json
    assert "ios_binding" not in auth.decode_token(web["token"])
    other = models.create_user("other@example.test", "another-password", "other")
    other_auth = headers({"token": web_server.create_token(other["id"], "user")})
    url = "/auth/ios/bindings/" + first["binding"]["id"]
    assert client.get("/auth/ios/bindings").status_code == 401
    assert client.delete(url).status_code == 401
    assert client.delete(url, headers=other_auth).status_code == 404
    assert client.get("/auth/ios/bindings", headers=other_auth).json["items"] == []
    assert client.get("/auth/me", headers=headers(first)).status_code == 200
    assert client.delete(url, headers=headers(web)).status_code == 200
    assert client.delete(url, headers=headers(web)).status_code == 200
    for path in ("/auth/me", "/favorites", "/settings", "/ai/result/1", "/ai/tts/audio/job",
                 "/auth/users", "/notifications", "/auth/ios/bindings"):
        denied = client.get(path, headers=headers(first))
        assert denied.status_code == 401 and denied.json["code"] == "binding_revoked", path
    retry = client.post("/auth/ios/bind", json=payload)
    assert retry.status_code == 409 and retry.json["code"] == "binding_revoked"
    assert client.post("/auth/ios/bind", json={**payload, "operation_id": uuid4().hex}).status_code == 409
    assert client.get("/auth/me", headers=headers(second)).status_code == 200
    assert client.get("/auth/ios/bindings", headers=headers(web)).json["items"] == [second["binding"]]
    models.rotate_token_version(first["user"]["id"])
    for session in (second, web):
        assert client.get("/auth/me", headers=headers(session)).status_code == 401
    assert client.post("/auth/ios/bind", json=credentials()).status_code == 200


def test_invalid_input_and_shared_limit(client):
    for invalid in ([], {}, credentials(login="  "), credentials(password=None),
                    credentials(password=[]), credentials(operation_id=[]), credentials(installation_secret="x")):
        assert client.post("/auth/ios/bind", json=invalid).status_code == 400
    for path in ["/auth/login", "/auth/ios/bind", "/auth/login", "/auth/ios/bind", "/auth/login"]:
        assert client.post(path, json=credentials(password="wrong")).status_code == 401
    denied = client.post("/auth/ios/bind", json=credentials())
    assert denied.status_code == 429 and int(denied.headers["Retry-After"]) > 0
    assert denied.json["retry_after"] == int(denied.headers["Retry-After"])
    assert denied.cache_control.private and denied.cache_control.no_store
    assert not ios_bindings.list_bindings(1)


@pytest.mark.parametrize("table", ["notifications", "ios_binding_mail", "ios_binding_operations"])
def test_abort_binding_transaction(client, table):
    db = models.get_db()
    db.execute(f"CREATE TRIGGER fail BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'fault'); END")
    payload = credentials()
    assert client.post("/auth/ios/bind", json=payload).status_code == 500
    for name in ("ios_bindings", "notifications", "ios_binding_mail", "ios_binding_operations"):
        assert db.execute("SELECT count(*) FROM " + name).fetchone()[0] == 0
    db.execute("DROP TRIGGER fail")
    assert client.post("/auth/ios/bind", json=payload).status_code == 200


def test_unconfigured_or_rejected_mail_preserves_binding(client, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY")
    first = client.post("/auth/ios/bind", json=credentials()).json
    assert first["binding"]["email_status"] == "unconfigured"
    assert not ios_bindings.deliver_next()
    monkeypatch.setenv("RESEND_API_KEY", "mock")
    notifier.send_email.side_effect = notifier.EmailDeliveryRejected("rejected")
    client.post("/auth/ios/bind", json=credentials())
    assert ios_bindings.deliver_next() and not ios_bindings.deliver_next()
    assert ios_bindings.list_bindings(1)[0]["email_status"] == "failed"
    assert client.get("/notifications", headers=headers(first)).json["unread"] == 2


def test_uncertain_mail_replays_exact_request_with_cutoff(client):
    notifier.send_email.side_effect = notifier.EmailDeliveryUncertain("timeout")
    client.post("/auth/ios/bind", json=credentials())
    assert ios_bindings.deliver_next()
    assert not ios_bindings.deliver_next()
    db = models.get_db()
    db.execute("UPDATE ios_binding_mail SET due_at=0")
    db.commit()
    assert ios_bindings.deliver_next()
    assert notifier.send_email.call_args_list[0] == notifier.send_email.call_args_list[1]
    db.execute("UPDATE ios_binding_mail SET due_at=0, first_attempt=1")
    db.commit()
    assert ios_bindings.deliver_next() and not ios_bindings.deliver_next()
    assert notifier.send_email.call_count == 2
    assert ios_bindings.list_bindings(1)[0]["email_status"] == "unknown"
