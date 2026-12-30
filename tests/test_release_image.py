"""Exercise release policy without a live registry, GitHub token or Docker daemon."""

from io import BytesIO, StringIO
import json
import subprocess
from urllib.error import HTTPError

import pytest

from scripts import check_image, publish_image, release_image


COMMIT = "a" * 40
MAIN = "refs/heads/main"
DEV = "refs/heads/dev"
STABLE = "refs/tags/v6.4.0"
FIX = STABLE + "-hotfix.10"


def release(ref, **kwargs):
    params = dict(event="push", ref=ref, commit=COMMIT, version="6.4.0", revision="0",
                  remote={MAIN: COMMIT, ref: "b" * 40, ref + "^{}": COMMIT})
    params.update(kwargs)
    return release_image.metadata(**params)


def test_stable_and_hotfix_tags_update_latest_last():
    stable = release(STABLE)
    assert stable["tags"] == "v6.4.0 latest"
    assert stable["override"] == stable["version"] == "v6.4.0"
    fix = release(FIX, remote={MAIN: COMMIT, FIX + "^{}": COMMIT, STABLE + "-hotfix.9": "old"})
    assert fix["tags"] == "v6.4.0-hotfix.10 v6.4.0 latest"
    assert fix["override"] == fix["version"] == "v6.4.0-hotfix.10"


@pytest.mark.parametrize("ref,changes", [
    (STABLE, {"revision": "1"}), (STABLE, {"version": "6.4.1"}),
    (STABLE, {"event": "workflow_dispatch"}), (DEV, {}),
    (STABLE + "-beta.1", {}), (STABLE + "-hotfix.0", {}), ("refs/tags/v6.04.0", {}),
    (STABLE, {"remote": {MAIN: COMMIT, STABLE: COMMIT}}),
    (STABLE, {"remote": {MAIN: "moved", STABLE + "^{}": COMMIT}}),
    (STABLE, {"remote": {MAIN: COMMIT, STABLE + "^{}": "moved"}}),
    (STABLE, {"remote": {MAIN: COMMIT, STABLE + "^{}": COMMIT, FIX: "later"}}),
    (FIX, {"remote": {MAIN: COMMIT, FIX + "^{}": COMMIT, "refs/tags/v6.10.0": "later"}}),
])
def test_release_rejects_invalid_or_stale_refs(ref, changes):
    with pytest.raises(ValueError):
        release(ref, **changes)


def test_beta_is_manual_and_only_for_the_current_dev_commit():
    args = dict(event="workflow_dispatch", revision="2", remote={DEV: COMMIT})
    beta = release(DEV, **args)
    assert beta["tags"] == "sha-aaaaaaa v6.4.0-beta.2 dev"
    assert beta["override"] == "" and beta["version"] == "v6.4.0-beta.2"
    for changed in ({"revision": "0"}, {"revision": "2\ntags=latest"}, {"remote": {DEV: "moved"}}):
        with pytest.raises(ValueError):
            release(DEV, **{**args, **changed})
    with pytest.raises(ValueError):
        release(MAIN, **args)


@pytest.mark.parametrize("bad_path", [None, "/", "/sw.js", "/health", "/auth/health", "/refresh/status"])
def test_smoke_check_requires_services_and_matching_assets(monkeypatch, bad_path):
    from urllib.parse import urlsplit

    seen = []
    build = "v6.4.0-hotfix.10-aaaaaaa"

    def open_url(url, timeout):
        path = urlsplit(url).path
        seen.append(path)
        marker = "APP_BUILD_ID" if path == "/" else "BUILD_ID"
        content = "wrong" if path == bad_path else build
        response = BytesIO(f"const {marker} = '{content}';".encode())
        response.status = 503 if path == bad_path else 200
        return response

    monkeypatch.setattr(check_image, "urlopen", open_url)
    if bad_path:
        with pytest.raises(ValueError):
            check_image.check(build)
    else:
        check_image.check(build)
        assert seen == ["/health", "/auth/health", "/refresh/status", "/", "/sw.js"]


IMAGE = "ghcr.io/rayyume/raynews"
BETA = "v6.4.0-beta.2"
DIGEST = "sha256:" + "b" * 64
MANIFEST = {"config": {"digest": DIGEST}}


def registry(monkeypatch, *responses):
    objects = iter([{"token": "test"}, *responses])
    urls = []

    def read(request, timeout):
        urls.append(request if isinstance(request, str) else request.full_url)
        response = next(objects)
        if isinstance(response, Exception):
            raise response
        return BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(release_image, "urlopen", read)
    return urls


def registry_error(status=404, code="MANIFEST_UNKNOWN"):
    body = json.dumps({"errors": [{"code": code}]}).encode()
    return HTTPError("https://ghcr.io", status, "Registry error", {}, BytesIO(body))


def test_beta_allows_only_confirmed_missing_tag(monkeypatch):
    urls = registry(monkeypatch, registry_error())
    release_image.check_beta(IMAGE, BETA, COMMIT)
    assert urls[-1] == f"https://ghcr.io/v2/rayyume/raynews/manifests/{BETA}"


@pytest.mark.parametrize("responses", [
    (registry_error(403, "DENIED"),), (registry_error(404, "NAME_UNKNOWN"),),
    (registry_error(503),), (TimeoutError(),), (MANIFEST, registry_error()),
])
def test_beta_read_errors_do_not_allow_overwriting_tags(monkeypatch, responses):
    registry(monkeypatch, *responses)
    with pytest.raises(OSError):
        release_image.check_beta(IMAGE, BETA, COMMIT)


@pytest.mark.parametrize("revision", [None, COMMIT[:7], "f" * 40])
def test_beta_refuses_unknown_or_different_revision(monkeypatch, revision):
    labels = {"org.opencontainers.image.revision": revision} if revision else None
    registry(monkeypatch, MANIFEST, {"config": {"Labels": labels}})
    with pytest.raises(ValueError, match="BETA_REVISION"):
        release_image.check_beta(IMAGE, BETA, COMMIT)


@pytest.mark.parametrize("indexed", [False, True])
def test_beta_can_retry_same_commit(monkeypatch, indexed):
    platform = {"os": "linux", "architecture": "amd64"}
    index = {"manifests": [{"platform": {"os": "unknown"}}, {"platform": platform, "digest": DIGEST}]}
    config = {"config": {"Labels": {"org.opencontainers.image.revision": COMMIT}}}
    urls = registry(monkeypatch, *([index] if indexed else []), MANIFEST, config)
    release_image.check_beta(IMAGE, BETA, COMMIT)
    assert urls[-1].endswith("/blobs/" + DIGEST)
    if indexed:
        assert urls[-2].endswith("/manifests/" + DIGEST)


@pytest.mark.parametrize("failure,status", [
    ("tag", "Local tagging failed"),
    ("push", "Push failed"),
    ("inspect", "Pushed, verification failed"),
    ("invalid", "Pushed, verification failed"),
    ("mismatch", "Pushed, digest mismatch"),
    (None, "Pushed and verified"),
])
def test_summary_reports_each_tag_and_stops_after_failure(monkeypatch, failure, status):
    tags = ["v6.4.0-hotfix.10", "v6.4.0", "latest"]
    calls = []
    summary = StringIO()

    def docker(args, **kwargs):
        command = "inspect" if args[1] == "buildx" else args[1]
        tag = args[-1].split(":")[-1]
        calls.append((tag, command))
        digest = DIGEST
        if tag == tags[1]:
            if command == failure:
                raise subprocess.CalledProcessError(1, args)
            if failure == "invalid":
                digest = "unknown"
            if failure == "mismatch":
                digest = "sha256:" + "c" * 64
        return f"Name: {args[-1]}\nDigest:   {digest}\n"

    monkeypatch.setattr(subprocess, "run", docker)
    monkeypatch.setattr(subprocess, "check_output", docker)
    if failure:
        with pytest.raises((subprocess.CalledProcessError, ValueError)):
            publish_image.publish("local:test", IMAGE, tags, summary)
        assert all(tag != "latest" for tag, _ in calls)
        assert "Digest: " not in summary.getvalue()
    else:
        publish_image.publish("local:test", IMAGE, tags, summary)
        assert calls == [(tag, cmd) for tag in tags for cmd in ("tag", "push", "inspect")]
        assert f"{IMAGE}@{DIGEST}" in summary.getvalue()
    rows = summary.getvalue()
    assert f"{IMAGE}:{tags[0]}` | Pushed and verified | {DIGEST}" in rows
    assert f"{IMAGE}:{tags[1]}` | {status}" in rows
    last = "Not attempted" if failure else "Pushed and verified"
    assert f"{IMAGE}:latest` | {last}" in rows
