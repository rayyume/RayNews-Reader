"""Validate an Actions image release against live Git refs, including on reruns."""

import os
from pathlib import Path
import re
import subprocess


NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = rf"{NUMBER}\.{NUMBER}\.{NUMBER}"
RELEASE = re.compile(rf"refs/tags/v({VERSION})(?:-hotfix\.([1-9][0-9]*))?")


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
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        for key, value in fields.items():
            print(f"{key}={value}", file=output)
    print(f"Validated {fields['version']} at {commit} for tags {fields['tags']}")


if __name__ == "__main__":
    main()
