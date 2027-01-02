"""Run native tests on a disposable simulator with two loopback HTTPS sites."""
import argparse
import json
import os
from pathlib import Path
import signal
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent / "RayNews/RayNews.xcodeproj"


def simctl(*args, check=True):
    return subprocess.run(["xcrun", "simctl", *args], text=True, check=check,
                          stdout=subprocess.PIPE).stdout.strip()


def start_site(port, label, cert, key):
    return subprocess.Popen([sys.executable, str(HERE / "fixture_server.py"),
                             "--cert", str(cert), "--key", str(key), "--port", str(port),
                             "--label", label], env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})


def wait_until_ready(server, port, cert):
    context = ssl.create_default_context(cafile=str(cert))
    for _ in range(120):
        if server.poll() is not None:
            raise RuntimeError(f"Fixture server failed on port {port}")
        try:
            with urlopen(f"https://localhost:{port}/auth/ios/capabilities", context=context, timeout=2) as r:
                if json.load(r).get("product") == "RayNews":
                    return
        except OSError:
            time.sleep(0.25)
    raise TimeoutError(f"Fixture server unavailable on port {port}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="iPhone-17-Pro-Max")
    parser.add_argument("--result", type=Path, help="Optional new .xcresult path to keep")
    parser.add_argument("--only-testing", action="append", default=[], metavar="TARGET[/CLASS[/TEST]]",
                        help="Limit the run to an Xcode test identifier. May be repeated.")
    parser.add_argument("--derived-data", type=Path, help="Reuse Xcode build products between test runs")
    options = parser.parse_args()
    runtimes = [r for r in json.loads(simctl("list", "runtimes", "-j"))["runtimes"]
                if r["isAvailable"] and r["identifier"].startswith("com.apple.CoreSimulator.SimRuntime.iOS-26-")]
    if not runtimes:
        raise SystemExit("Install an iOS 26 Simulator runtime in Xcode first.")
    with TemporaryDirectory(prefix="RayNews-iOS-") as directory:
        folder = Path(directory)
        cert, key = folder / "localhost.pem", folder / "localhost.key"
        subprocess.run([
            "openssl", "req", "-newkey", "rsa:2048", "-x509", "-nodes", "-days", "1",
            "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost",
            "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-addext", "extendedKeyUsage=serverAuth", "-addext", "basicConstraints=critical,CA:TRUE",
        ], check=True)
        servers = []
        device = None
        try:
            for port, label in [(18443, "A"), (18444, "B")]:
                servers.append(start_site(port, label, cert, key))
                wait_until_ready(servers[-1], port, cert)
            device = simctl("create", "RayNews QA", "com.apple.CoreSimulator.SimDeviceType." + options.model,
                            runtimes[-1]["identifier"])
            simctl("boot", device)
            subprocess.run(["xcrun", "simctl", "bootstatus", device, "-b"], check=True)
            simctl("keychain", device, "add-root-cert", str(cert))
            options_xc = ["xcodebuild", "-scheme", "RayNews", "-project", str(PROJECT),
                          "-destination", f"platform=iOS Simulator,id={device}",
                          "-parallel-testing-enabled", "NO", "-jobs", "3",
                          "-derivedDataPath", str(options.derived_data or folder / "build")]
            options_xc.extend(f"-only-testing:{test}" for test in options.only_testing)
            if options.result:
                options_xc += ["-resultBundlePath", str(options.result)]
            subprocess.run(options_xc + ["test"], check=True,
                           env={**os.environ, "TEST_RUNNER_RAYNEWS_LOCAL_FIXTURES": "1"})
        finally:
            for server in servers:
                if server.poll() is None:
                    server.send_signal(signal.SIGINT)
                server.wait(timeout=10)
            if device:
                simctl("shutdown", device, check=False)
                simctl("delete", device)


if __name__ == "__main__":
    main()
