"""Starts the Apply E2E stack (playwright.apply.config.ts): a real upstream, a real gatewayd with an admin
socket (V6), and zaaf-console in apply mode on port 8093 serving the built console. The gateway's
configuration is the console's base and the live file Apply writes.

gatewayd rejects listener port 0, so the listener port is chosen at random and the start is retried with a
new port when gatewayd exits before it is ready (the port was taken). The metrics endpoint takes port 0.
The listener port is written to .local-e2e-apply-listener for the tests, and .local-e2e-apply-stack.json
names the live file, the admin socket and a copy of the gateway's first configuration. A retried attempt
(CI) runs on this same stack; the tests use these to put the gateway back on its first configuration, the way
an operator would (restore the file, `gatewayd reload`, Adopt live file).

The console runs with a short re-authentication window (ZAAF_E2E_REAUTH_SECONDS, default 3 s instead of
10 min) so the E2E can reach the 403 `reauth_required` flow with real sessions. Only this constant is set;
the console's code is unchanged.

Stops on SIGTERM or SIGINT. gatewayd gets SIGINT: SIGTERM would make it drain for about 55 s.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent
REPO = WEB.parent.parent
CONSOLE_PORT = 8093
STATE = WEB / ".local-e2e-apply-state"
LISTENER_FILE = WEB / ".local-e2e-apply-listener"
STACK_FILE = WEB / ".local-e2e-apply-stack.json"
START_ATTEMPTS = 20
READY_SECONDS = 20
HOSTNAME = "api.localhost"
STUB = (
    "import sys, zaaf_console.sessions as s\n"
    "s.REAUTH_WINDOW_SECONDS = float(sys.argv.pop(1))\n"
    "from zaaf_console.cli import main\n"
    "raise SystemExit(main())\n"
)


class Upstream(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - the http.server hook name
        body = b"e2e upstream\n"
        self.send_response(200)
        self.send_header("content-type", "text/plain")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - signature of the base class
        pass


def config(listener: int, upstream: int, admin: Path) -> dict:
    document = json.loads((REPO / "examples/standalone/gateway.json").read_text())
    spec = document["spec"]
    spec["listeners"][0]["address"] = f"127.0.0.1:{listener}"
    spec["admin"]["socket_path"] = str(admin)
    spec["telemetry"]["metrics_address"] = "127.0.0.1:0"
    spec["backends"][0]["endpoints"][0]["address"] = f"127.0.0.1:{upstream}"
    spec["routes"][0]["hostnames"] = [HOSTNAME]
    return document


def ready(admin: Path) -> bool:
    """True when GET /health/ready on the admin socket answers 200."""
    try:
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(1)
            probe.connect(str(admin))
            probe.sendall(b"GET /health/ready HTTP/1.1\r\nHost: admin\r\nConnection: close\r\n\r\n")
            return probe.recv(64).startswith(b"HTTP/1.1 200")
    except OSError:
        return False


def start_gatewayd(gatewayd: str, work: Path, upstream: int) -> tuple[subprocess.Popen[bytes], Path, int]:
    admin = work / "admin.sock"
    path = work / "managed" / "gateway.json"
    path.parent.mkdir()
    for attempt in range(START_ATTEMPTS):
        listener = random.randrange(20000, 60000)
        path.write_text(json.dumps(config(listener, upstream, admin), indent=2) + "\n")
        admin.unlink(missing_ok=True)
        log = (work / f"gatewayd-{attempt}.log").open("wb")
        process = subprocess.Popen([gatewayd, "serve", f"--config={path}"], stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + READY_SECONDS
        while time.monotonic() < deadline and process.poll() is None:
            if ready(admin):
                return process, path, listener
            time.sleep(0.1)
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    raise SystemExit("gatewayd did not start; see the logs in " + str(work))


def main() -> None:
    python = os.environ.get("ZAAF_CONSOLE_PYTHON", str(REPO / "python/local-console/.venv/bin/python"))
    gatewayd = os.environ.get("ZAAF_GATEWAYD", str(REPO / "target/release/gatewayd"))
    reauth = os.environ.get("ZAAF_E2E_REAUTH_SECONDS", "3")
    shutil.rmtree(STATE, ignore_errors=True)
    # sun_path is about 104 bytes on macOS, so the admin socket needs a short directory.
    work = Path(tempfile.mkdtemp(prefix="zg-apply-", dir="/tmp"))

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    try:
        gateway, live, listener = start_gatewayd(gatewayd, work, upstream.server_address[1])
    except BaseException:  # no binary, or it never came up: leave nothing behind
        upstream.shutdown()
        shutil.rmtree(work, ignore_errors=True)
        raise
    LISTENER_FILE.write_text(f"{listener}\n")
    initial = work / "initial.json"
    shutil.copyfile(live, initial)
    STACK_FILE.write_text(json.dumps({"live": str(live), "admin_socket": str(work / "admin.sock"), "initial": str(initial)}) + "\n")

    console = subprocess.Popen([
        python, "-c", STUB, reauth,
        "--config", str(live),
        "--admin-socket", str(work / "admin.sock"),
        "--gatewayd", gatewayd,
        "--state-dir", str(STATE),
        "--port", str(CONSOLE_PORT),
        "--static-dir", str(WEB / "dist"),
    ])

    def stop(*_: object, code: int = 0) -> None:
        console.terminate()
        if gateway.poll() is None:
            gateway.send_signal(signal.SIGINT)
        deadline = time.monotonic() + 8  # one shared budget: a test run has nothing worth draining
        for process in (console, gateway):
            try:
                process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        upstream.shutdown()
        shutil.rmtree(work, ignore_errors=True)
        LISTENER_FILE.unlink(missing_ok=True)
        STACK_FILE.unlink(missing_ok=True)
        sys.exit(code)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while console.poll() is None and gateway.poll() is None:
        time.sleep(0.5)
    print("the console or gatewayd exited by itself", file=sys.stderr)
    stop(code=1)


if __name__ == "__main__":
    main()
