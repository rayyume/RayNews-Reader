"""Probe the running image over loopback, without publishing any host ports."""

import sys
import time
from urllib.request import urlopen


def check(build_id):
    for url in ("http://127.0.0.1/health", "http://127.0.0.1:8082/auth/health",
                "http://127.0.0.1:8081/refresh/status"):
        with urlopen(url, timeout=2) as response:
            if response.status != 200:
                raise ValueError(f"Unexpected status for {url}: {response.status}")
    for path, marker in (("/", "APP_BUILD_ID"), ("/sw.js", "BUILD_ID")):
        with urlopen("http://127.0.0.1" + path, timeout=2) as response:
            if f"const {marker} = '{build_id}';".encode() not in response.read():
                raise ValueError(f"Expected {build_id} in {path}")


if __name__ == "__main__":
    deadline = time.monotonic() + 90
    while True:
        try:
            check(sys.argv[1])
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)
    print(f"All three services are ready and both pages match {sys.argv[1]}")
