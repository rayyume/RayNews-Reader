"""Exercise release policy without a live registry, GitHub token or Docker daemon."""

from io import BytesIO

import pytest

from scripts import check_image, release_image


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
