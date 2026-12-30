"""Validate an Actions image release against live Git refs, including on reruns."""

import json
import os
from pathlib import Path
import re
import subprocess
from urllib.error import HTTPError
from urllib.request import Request, urlopen


NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"
RELEASE = re.compile(rf"refs/tags/v({VERSION})(?:-hotfix\.([1-9][0-9]*))?")
MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))


def check_beta(image, tag, commit):
    """Read public GHCR metadata without exposing write credentials to validation."""
    if not image.startswith("ghcr.io/"):
        raise ValueError("Beta checks require GHCR")
    package = image.removeprefix("ghcr.io/")
    auth = f"https://ghcr.io/token?service=ghcr.io&scope=repository:{package}:pull"
    with urlopen(auth, timeout=15) as response:
        token = json.load(response)["token"]

    def read(kind, ref):
        request = Request(f"https://ghcr.io/v2/{package}/{kind}/{ref}")
        # Blob downloads may redirect to a different host.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        if kind == "manifests":
            request.add_header("Accept", MANIFEST_TYPES)
        with urlopen(request, timeout=15) as response:
            return json.load(response)

    try:
        manifest = read("manifests", tag)
    except HTTPError as exc:
        # Only an explicit missing tag permits publication. Missing blobs,
        # denied access, timeouts and generic proxy 404s must fail closed.
        if exc.code == 404 and [e["code"] for e in json.load(exc)["errors"]] == ["MANIFEST_UNKNOWN"]:
            return
        raise

    def digest(entry):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", entry["digest"]):
            raise ValueError(f"Invalid digest for {tag}")
        return entry["digest"]

    if "manifests" in manifest:
        # Buildx indexes can include provenance alongside the runnable image.
        images = [item for item in manifest["manifests"]
                  if item.get("platform", {}).get("os") == "linux"
                  and item["platform"].get("architecture") == "amd64"]
        if len(images) != 1:
            raise ValueError(f"Cannot identify the linux/amd64 image for {tag}. Check GHCR manually.")
        manifest = read("manifests", digest(images[0]))
    config = read("blobs", digest(manifest["config"]))
    labels = config["config"].get("Labels") or {}
    revision = labels.get("org.opencontainers.image.revision")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError(f"{tag} has no verified full commit. Check GHCR and choose an unused BETA_REVISION.")
    if revision != commit:
        raise ValueError(f"{tag} already belongs to {revision}. Increment BETA_REVISION before publishing.")


def release_order(match):
    return (*map(int, match[1].split(".")), int(match[2] or 0))


def metadata(event, ref, commit, version, revision, remote):
    """List the most specific tag first and update the moving alias last."""
    if not re.fullmatch(VERSION, version):
        raise ValueError("Invalid VERSION")
    short = commit[:7]
    if event == "workflow_dispatch" and ref == "refs/heads/dev":
        if remote.get(ref) != commit:
            raise ValueError("Only the current dev tip can publish a beta")
        if not re.fullmatch(r"[1-9][0-9]*", revision):
            raise ValueError("Beta requires a positive BETA_REVISION")
        label = f"v{version}-beta.{revision}"
        tags = [f"sha-{short}", label, "dev"]
        override = ""
    elif event == "push" and (tag := RELEASE.fullmatch(ref)):
        if version != tag[1] or revision != "0":
            raise ValueError("Release tag must match VERSION and BETA_REVISION must be 0")
        # ls-remote supplies a peeled ref only for an annotated tag.
        if remote.get(ref + "^{}") != commit or remote.get("refs/heads/main") != commit:
            raise ValueError("Expected a live annotated tag on the current main tip")
        for name in remote:
            other = RELEASE.fullmatch(name)
            if other and release_order(other) > release_order(tag):
                raise ValueError(f"Newer release tag already exists: {name}")
        label = override = ref.removeprefix("refs/tags/")
        tags = [label]
        if tag[2]:
            tags.append(f"v{version}")
        tags.append("latest")
    else:
        raise ValueError("Expected a release tag push or manual dispatch on dev")
    return {"commit": commit, "short": short, "version": label, "override": override,
            "tags": " ".join(tags)}


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def main():
    commit = git("rev-parse", "HEAD")
    if commit != git("rev-parse", os.environ["GITHUB_SHA"] + "^{commit}"):
        raise ValueError("Checkout does not match the triggering commit")
    refs = git("ls-remote", "origin", "refs/heads/main", "refs/heads/dev", "refs/tags/v*")
    remote = {name: sha for sha, name in (row.split() for row in refs.splitlines())}
    fields = metadata(os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"], commit,
                      Path("VERSION").read_text().strip(), Path("BETA_REVISION").read_text().strip(), remote)
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        check_beta(os.environ["IMAGE"], fields["version"], commit)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        for key, value in fields.items():
            print(f"{key}={value}", file=output)
    print(f"Validated {fields['version']} at {commit} for tags {fields['tags']}")


if __name__ == "__main__":
    main()
