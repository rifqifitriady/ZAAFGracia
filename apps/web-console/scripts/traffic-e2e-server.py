"""Starts the live-traffic E2E stack (playwright.traffic.config.ts): an upstream, a real gatewayd with
loopback metrics, and zaaf-console on port 8092 serving the built console with that configuration as
its base.

The upstream binds port 0. gatewayd needs fixed ports in its configuration (the console reads only a
fixed metrics port), so the listener and metrics ports are chosen at random and the start is retried
with new ones when gatewayd cannot bind them. The `down` upstream's port is reserved for the whole run
by a listening socket that resets every connection (see `DeadUpstream`), so nobody else can take it and
the gateway records an upstream failure.

The listener port is written to .local-e2e-traffic-listener for the test. Runs until SIGTERM or SIGINT,
then stops gatewayd and the console.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent
REPO = WEB.parent.parent
CONSOLE_PORT = 8092
STATE = WEB / ".local-e2e-traffic-state"
LISTENER_FILE = WEB / ".local-e2e-traffic-listener"


class Upstream(BaseHTTPRequestHandler):
    """200 for /api/e2e, 404 for /api/e2e/missing, 500 for /api/e2e/fail."""

    def do_GET(self) -> None:  # noqa: N802 - the http.server hook name
        status = 404 if self.path.startswith("/api/e2e/missing") else 500 if self.path.startswith("/api/e2e/fail") else 200
        body = b"e2e\n"
        self.send_response(status)
        self.send_header("content-type", "text/plain")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - signature of the base class
        pass


class DeadUpstream:
    """The `down` upstream: a loopback port that never answers, so the gateway records upstream failures.

    A listening socket is bound to port 0 and kept open for the whole run, so the OS gives that port to no
    one else (a probe that is closed and whose number is used later leaves a window in which another process
    could take the port and answer). A thread accepts every connection and resets it at once (SO_LINGER 0),
    which the gateway sees as a connection reset: an upstream failure, quickly. A bound socket that never
    listens would be closer to "nobody listens", but macOS silently drops connects to it (they time out),
    which would make the test slow; this behaves the same on Linux and macOS."""

    def __init__(self) -> None:
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(16)
        self.port: int = self.socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self.socket.accept()
            except OSError:  # closed by stop()
                return
            with connection:
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))

    def close(self) -> None:
        self.socket.close()


def config(listener: int, metrics: int, upstream: int, dead: int, admin: Path) -> dict:
    document = json.loads((REPO / "examples/standalone/gateway.json").read_text())
    spec = document["spec"]
    spec["listeners"][0]["address"] = f"127.0.0.1:{listener}"
    spec["admin"]["socket_path"] = str(admin)
    spec["telemetry"]["metrics_address"] = f"127.0.0.1:{metrics}"
    spec["backends"][0]["endpoints"][0]["address"] = f"127.0.0.1:{upstream}"
    spec["backends"].append({**json.loads(json.dumps(spec["backends"][0])), "id": "down"})
    spec["backends"][1]["endpoints"][0]["address"] = f"127.0.0.1:{dead}"
    spec["routes"][0]["hostnames"] = ["api.e2e.test"]
    down = json.loads(json.dumps(spec["routes"][0]))
    down.update(id="down-route", policy_ids=[])
    down["matches"][0]["path"]["value"] = "/down"
    down["action"]["backend_refs"] = [{"backend_id": "down", "weight": 1}]
    spec["routes"].append(down)
    return document


def metrics_answer(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=1) as answer:
            return answer.status == 200
    except OSError:
        return False


def start_gatewayd(gatewayd: str, work: Path, upstream: int, dead: int) -> tuple[subprocess.Popen[bytes], Path, int]:
    for attempt in range(20):
        listener, metrics = random.sample(range(20000, 60000), 2)
        path = work / "gateway.json"
        path.write_text(json.dumps(config(listener, metrics, upstream, dead, work / "admin.sock"), indent=2))
        log = (work / f"gatewayd-{attempt}.log").open("wb")
        process = subprocess.Popen([gatewayd, "serve", f"--config={path}"], stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and process.poll() is None:
            if metrics_answer(metrics):
                # The answer must come from this gatewayd: if it already exited (a port was taken and the
                # answer was someone else's), try other ports.
                time.sleep(0.2)
                if process.poll() is None:
                    return process, path, listener
                break
            time.sleep(0.1)
        process.terminate()
        process.wait()  # a port was taken (or the start was too slow): try other ports
    raise SystemExit("gatewayd did not start; see the logs in " + str(work))


def main() -> None:
    python = os.environ.get("ZAAF_CONSOLE_PYTHON", str(REPO / "python/local-console/.venv/bin/python"))
    gatewayd = os.environ.get("ZAAF_GATEWAYD", str(REPO / "target/release/gatewayd"))
    shutil.rmtree(STATE, ignore_errors=True)
    # The admin socket path must stay short (sun_path), so the gateway's files live in the system temp dir.
    work = Path(tempfile.mkdtemp(prefix="zg-e2e-"))

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    dead = DeadUpstream()
    try:
        gateway, config_path, listener = start_gatewayd(gatewayd, work, upstream.server_address[1], dead.port)
    except BaseException:  # no gatewayd binary, or it never came up: do not leave the temp dir behind
        dead.close()
        shutil.rmtree(work, ignore_errors=True)
        raise
    LISTENER_FILE.write_text(f"{listener}\n")

    console = subprocess.Popen([
        python, "-m", "zaaf_console",
        "--config", str(config_path),
        "--gatewayd", gatewayd,
        "--state-dir", str(STATE),
        "--port", str(CONSOLE_PORT),
        "--static-dir", str(WEB / "dist"),
    ])

    def stop(*_: object) -> None:
        for process in (console, gateway):
            if process.poll() is None:
                process.terminate()
        deadline = time.monotonic() + 3  # one shared budget: a test run has nothing worth draining
        for process in (console, gateway):
            try:
                process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        upstream.shutdown()
        dead.close()
        shutil.rmtree(work, ignore_errors=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while console.poll() is None and gateway.poll() is None:
        time.sleep(0.5)
    stop()


if __name__ == "__main__":
    main()
