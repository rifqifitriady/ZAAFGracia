"""Starts the managed-console real stack (playwright.managed.config.ts): PostgreSQL 17 (a throwaway cluster),
the real control plane (`gateway_control`, C1/C2 code, with `payments` created and two generations published
through its API and the real `gatewayd` validator), a fake OIDC identity provider and the real console server
(`zaaf-console-managed`) on port 8095 serving the built console.

A small stack-control server on 8197 changes who the browser signs in as:

    POST /idp   {"login_as": "vera"}

Needs PostgreSQL 17 (PG_BIN, the bin directory of a local install, for a throwaway cluster; or GATEWAY_CONTROL_TEST_DSN, a
server to create databases on, as in CI) and ZAAF_GATEWAYD (or target/release/gatewayd). Runs until
SIGTERM or SIGINT. Rollout, policy and node-detail endpoints exist only once C3a is merged: this stack covers
what C1/C2 provide (sets, revisions, audit, roles).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent
REPO = WEB.parent.parent
sys.path.insert(0, str(REPO / "python" / "managed-console" / "tests"))

from fake_idp import FakeIdp, SigningKey  # noqa: E402
from pki import TestCa  # noqa: E402
from real_stack import real_stack  # noqa: E402

CONSOLE_PORT = 8095
CONTROL_PORT = 8197
IDP: FakeIdp | None = None


class Control(BaseHTTPRequestHandler):
    """Only a program on this host posts here: a request that carries an Origin header (a web page, from any site)
    is refused, and an unknown path, key or body that is not an object is a 400."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def reply(self, status: int) -> None:
        self.send_response(status)
        self.send_header("content-length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("origin") is not None:
            return self.reply(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        except (ValueError, TypeError):
            return self.reply(400)
        if self.path != "/idp" or IDP is None:
            return self.reply(404)
        if not isinstance(body, dict) or set(body) != {"login_as"} or not (body["login_as"] is None or isinstance(body["login_as"], str)):
            return self.reply(400)
        IDP.login_as = body["login_as"]
        self.reply(204)


def main() -> int:
    global IDP
    work = Path(tempfile.mkdtemp(prefix="zaaf-managed-real-"))
    os.chmod(work, 0o700)
    IDP = FakeIdp(TestCa(work), SigningKey("e2e-real-key"))
    control = ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), Control)
    threading.Thread(target=control.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    console = None
    status = 0
    try:
        with real_stack(work, IDP) as stack:
            config = work / "console.json"
            config.write_text(json.dumps({
                "listen": {"address": f"127.0.0.1:{CONSOLE_PORT}"},
                "public_origin": f"http://127.0.0.1:{CONSOLE_PORT}",
                "control_plane": {"url": stack.url},
                "oidc": {"issuer": IDP.issuer, "client_id": "zaaf-console", "ca_file": str(IDP.ca_file)},
                "static_dir": str(WEB / "dist"),
            }))
            console = subprocess.Popen([sys.executable, "-m", "zaaf_console_managed", "serve", "--config", str(config)])
            while not stop.is_set() and console.poll() is None:
                time.sleep(0.2)
            # The console server ending on its own is a failure of the stack, whatever code it gave.
            if not stop.is_set() and console is not None and console.returncode is not None:
                status = console.returncode or 1
    finally:
        if console is not None:
            console.terminate()
            try:
                console.wait(timeout=8)
            except subprocess.TimeoutExpired:
                console.kill()
        control.shutdown()
        IDP.stop()
        shutil.rmtree(work, ignore_errors=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
