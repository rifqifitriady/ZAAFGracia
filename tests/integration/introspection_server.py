"""A local HTTPS token introspection endpoint (RFC 7662) for the introspection tests.

The endpoint is served at `/introspect` on `localhost` with a certificate from the test CA. `tokens` maps a
token to the JSON answer; a token that is not in it is answered `{"active": false}`. Everything a test needs to
misbehave is a field that can be changed while the server runs: `latency` (seconds before the answer),
`behaviour` (`"ok"`, `"redirect"`, `"oversize"`, `"bad_json"`, `"not_json"`, `"status"`, `"stall"`, `"trickle"`), `status`
(for `"status"`) and `hold` (a threading.Event a `"stall"` request waits for). `requests` keeps what the gateway
sent: the token, the credentials header, the content type and the raw body, so a test can check the exact form
of the call and that no call was made.
"""

from __future__ import annotations

import json
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

ISSUER = "https://idp.e2e.test"
AUDIENCE = "orders"


def active(sub: str = "alice", **claims: Any) -> dict[str, Any]:
    """An active answer that the gateway accepts: right issuer and audience, valid for an hour."""
    now = int(time.time())
    return {"active": True, "iss": ISSUER, "aud": AUDIENCE, "sub": sub, "iat": now, "exp": now + 3600, **claims}


class IntrospectionServer:
    def __init__(self, cert_file: Path, key_file: Path) -> None:
        self.tokens: dict[str, dict[str, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        self.latency = 0.0
        self.behaviour = "ok"
        self.status = 500
        self.hold = threading.Event()
        self.in_flight = 0
        self.peak = 0
        self.redirect_followed = 0
        self._lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, body: bytes, content_type: str = "application/json", extra: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("content-type", content_type)
                self.send_header("content-length", str(len(body)))
                for name, value in (extra or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path == "/elsewhere":
                    server.redirect_followed += 1
                self._send(200, b"{}")

            def do_POST(self) -> None:
                size = int(self.headers.get("content-length", "0"))
                raw = self.rfile.read(size)
                form = parse_qs(raw.decode(errors="replace"), keep_blank_values=True)
                token = form.get("token", [""])[0]
                with server._lock:
                    server.requests.append(
                        {
                            "path": self.path,
                            "token": token,
                            "authorization": self.headers.get("authorization"),
                            "content_type": self.headers.get("content-type"),
                            "accept": self.headers.get("accept"),
                            "body": raw.decode(errors="replace"),
                            "form": form,
                        }
                    )
                    server.in_flight += 1
                    server.peak = max(server.peak, server.in_flight)
                try:
                    if server.behaviour == "stall":
                        server.hold.wait(30)
                    elif server.latency:
                        time.sleep(server.latency)
                    self._answer(token)
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                    pass
                finally:
                    with server._lock:
                        server.in_flight -= 1

            def _answer(self, token: str) -> None:
                behaviour = server.behaviour
                if behaviour == "redirect":
                    self._send(302, b"", extra={"location": f"https://localhost:{server.port}/elsewhere"})
                elif behaviour == "oversize":
                    self._send(200, json.dumps({"active": False, "padding": "x" * 200_000}).encode())
                elif behaviour == "bad_json":
                    self._send(200, b'{"active": tru')
                elif behaviour == "not_json":
                    self._send(200, b"<html>login</html>", content_type="text/html")
                elif behaviour == "status":
                    self._send(server.status, b'{"error": "server_error"}')
                elif behaviour == "trickle":
                    # The head at once, then the body a byte every 200 ms: it ends long after any deadline of a test.
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", "400")
                    self.end_headers()
                    for _ in range(400):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.2)
                else:
                    self._send(200, json.dumps(server.tokens.get(token, {"active": False})).encode())

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 256  # a test opens more connections at once than the default backlog of 5

            def handle_error(self, request: Any, client_address: Any) -> None:
                pass  # a client that gives up (a deadline, a refused certificate) is not worth a traceback

        self.httpd = Server(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_file, key_file)
        # The handshake runs in the thread of the connection, so one that stalls blocks nothing else.
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True, do_handshake_on_connect=False)
        self.port = self.httpd.server_address[1]
        self.url = f"https://localhost:{self.port}/introspect"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def calls(self) -> int:
        with self._lock:
            return len(self.requests)

    def stop(self) -> None:
        self.hold.set()
        self.httpd.shutdown()
        self.httpd.server_close()
