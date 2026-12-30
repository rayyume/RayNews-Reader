"""Publish one tested Docker image in order, recording partial failures in Actions."""

import os
import re
import subprocess


def remote_digest(ref):
    output = subprocess.check_output(["docker", "buildx", "imagetools", "inspect", ref], text=True)
    match = re.search(r"^Digest:[ \t]+(sha256:[0-9a-f]{64})[ \t]*$", output, re.MULTILINE)
    if not match:
        raise ValueError(f"Missing or malformed digest for {ref}")
    return match[1]


def publish(candidate, image, tags, summary):
    if not tags:
        raise ValueError("No image tags to publish")
    rows = {f"{image}:{tag}": ("Not attempted", "") for tag in tags}
    expected = None
    try:
        for ref in rows:
            rows[ref] = ("Local tagging failed", "")
            subprocess.run(["docker", "tag", candidate, ref], check=True)
            rows[ref] = ("Push failed — check GHCR", "")
            subprocess.run(["docker", "push", ref], check=True)
            rows[ref] = ("Pushed, verification failed", "")
            digest = remote_digest(ref)
            if expected and digest != expected:
                rows[ref] = ("Pushed, digest mismatch", digest)
                raise ValueError(f"{ref} has digest {digest}, expected {expected}")
            expected = digest
            rows[ref] = ("Pushed and verified", digest)
    finally:
        print("| Image | Status | Remote digest |", file=summary)
        print("|---|---|---|", file=summary)
        for ref, (status, digest) in rows.items():
            print(f"| `{ref}` | {status} | {digest or '—'} |", file=summary)
    print(f"\nDigest: `{image}@{expected}`", file=summary)


if __name__ == "__main__":
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(f"### RayNews {os.environ['BUILD_ID']}\nCommit: {os.environ['COMMIT']}\n", file=summary)
        publish(os.environ["CANDIDATE"], os.environ["IMAGE"], os.environ["TAGS"].split(), summary)
