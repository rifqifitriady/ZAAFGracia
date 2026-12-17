"""The real uvicorn server, started on an ephemeral loopback port with exactly the options the CLI
hands it (`cli.server_options`), driven by raw sockets: what happens to a slow body, an oversized
header, a client that never finishes its headers, a TLS 1.1 client, and a stop while requests are open.

Only the numbers that would make a test wait for half a minute are overridden, and each override is
named at the call. What these tests prove is the behaviour the README promises, including the gap it
admits to: slowloris is not defended here (see `test_connections_that_never_finish_their_headers...`).
"""

from __future__ import annotations

import json
import logging
import socket
import ssl
import threading
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from fake_control_plane import FakeControlPlane
from fake_idp import CLIENT_ID, FakeIdp
from pki import TestCa

from zaaf_console_managed import cli, forward
from zaaf_console_managed.app import create_app
from zaaf_console_managed.forward import ALLOW_LIST, Route
from zaaf_console_managed.settings import Settings, parse_settings

SET = "0b0f4a4e-2d63-4c52-9d7e-6a1f0c0e9a11"
POST_ROUTE = Route("POST", "/sets/{set}/echo", "/deployment-sets/{set}/echo", timeout=20.0)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class Live:
    port: int
    settings: Settings
    server: uvicorn.Server
    thread: threading.Thread
    idp: FakeIdp
    cp: FakeControlPlane
    app: Any
    opened: list[socket.socket] = field(default_factory=list)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def connect(self) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.opened.append(sock)
        return sock

    def sign_in(self) -> tuple[str, str]:
        """The browser round trip over the real socket. Returns the session cookie and the CSRF token."""
        with httpx2.Client(base_url=self.origin, trust_env=False) as client:
            login = client.get("/auth/login", follow_redirects=False)
            callback = self.idp.authorize(login.headers["location"], sub="alice")
            client.get("/auth/callback", params=callback, follow_redirects=False)
            token = client.get("/api/auth/session").json()["csrf_token"]
            return client.cookies["zaaf_session"], token

    def slow_upload(self, *, declared: int = 1000, sent: bytes = b'{"a":') -> socket.socket:
        """A signed-in POST that declares `declared` bytes and sends only `sent`."""
        cookie, token = self.sign_in()
        sock = self.connect()
        head = (
            f"POST /api/managed/sets/{SET}/echo HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: {self.origin}\r\n"
            f"X-ZAAF-Console: 1\r\nX-CSRF-Token: {token}\r\nCookie: zaaf_session={cookie}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {declared}\r\n\r\n"
        )
        sock.sendall(head.encode() + sent)
        return sock


def read_all(sock: socket.socket, *, timeout: float = 5.0) -> bytes:
    """Everything the server sends until it closes the connection (or `timeout` passes)."""
    sock.settimeout(timeout)
    data = b""
    try:
        while chunk := sock.recv(65536):
            data += chunk
    except (TimeoutError, ConnectionResetError):
        pass
    return data


def is_closed_by_server(sock: socket.socket, *, timeout: float) -> bool:
    """True when the server ends the connection within `timeout` (what it still had to say is read and dropped)."""
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            sock.settimeout(max(0.01, deadline - time.monotonic()))
            if sock.recv(65536) == b"":
                return True
    except ConnectionResetError:
        return True
    except TimeoutError:
        return False
    return False


@contextmanager
def serving(
    idp: FakeIdp, static_dir: Path, *, overrides: dict[str, Any] | None = None, tls: Any = None, plane: FakeControlPlane | None = None,
) -> Iterator[Live]:
    port = free_port()
    listen: dict[str, Any] = {"address": f"127.0.0.1:{port}"}
    if tls is not None:
        listen.update(tls_cert_file=str(tls.cert_file), tls_key_file=str(tls.key_file))
    settings = parse_settings({
        "listen": listen, "public_origin": f"http://127.0.0.1:{port}", "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": idp.issuer, "client_id": CLIENT_ID, "ca_file": str(idp.ca_file), "scopes": ["openid", "offline_access"]},
        "static_dir": str(static_dir),
    })
    cp = plane or FakeControlPlane()
    app = create_app(settings, routes=(*ALLOW_LIST, POST_ROUTE), plane_transport=httpx2.ASGITransport(app=cp))
    server = uvicorn.Server(uvicorn.Config(app, **{**cli.server_options(settings), **(overrides or {})}))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the server did not start"
        time.sleep(0.02)
    live = Live(port, settings, server, thread, idp, cp, app)
    try:
        yield live
    finally:
        server.should_exit = True
        thread.join(30)
        for sock in live.opened:
            sock.close()
        assert not thread.is_alive(), "the server did not stop"


@pytest.fixture
def short_body_deadline(monkeypatch: pytest.MonkeyPatch) -> float:
    monkeypatch.setattr(forward, "BODY_READ_SECONDS", 0.5)
    return 0.5


# --- the body -------------------------------------------------------------------------------------------


def test_a_body_that_stops_arriving_is_a_408_and_the_connection_is_released(
    idp: FakeIdp, static_dir: Path, short_body_deadline: float
) -> None:
    with serving(idp, static_dir, overrides={"timeout_keep_alive": 1}) as live:  # 1 s instead of 5: the 408 leaves its connection open that long
        sock = live.slow_upload()
        started = time.monotonic()
        answer = read_all(sock)  # the server answers, then closes the connection after the keep-alive time
        elapsed = time.monotonic() - started
        head, _, body = answer.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 408 ") and b"application/problem+json" in head
        assert json.loads(body)["code"] == "request_invalid"
        assert 0.4 < elapsed < 4
        assert live.cp.calls == []  # nothing reached the control plane
        # the session's slot is free again: a normal call on a new connection works
        cookie, _ = live.sign_in()
        with httpx2.Client(base_url=live.origin, trust_env=False, cookies={"zaaf_session": cookie}) as client:
            assert client.get("/api/auth/session").status_code == 200


def test_the_server_never_names_itself_and_ignores_forwarded_headers(idp: FakeIdp, static_dir: Path) -> None:
    with serving(idp, static_dir) as live, httpx2.Client(base_url=live.origin, trust_env=False) as client:
        answer = client.get("/health/live", headers={"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"})
        assert answer.status_code == 200 and "server" not in answer.headers
        assert "strict-transport-security" not in answer.headers  # X-Forwarded-Proto did not turn https on


def test_a_forwarded_for_header_does_not_buy_a_fresh_sign_in_bucket(idp: FakeIdp, static_dir: Path) -> None:
    """The limiter keys on the TCP peer. A server that trusted X-Forwarded-For (uvicorn does for loopback peers when
    `proxy_headers` is on) would give every spoofed address its own 20 sign-in starts."""
    with serving(idp, static_dir) as live, httpx2.Client(base_url=live.origin, trust_env=False) as client:
        answers = [
            client.get("/auth/login", headers={"X-Forwarded-For": f"203.0.113.{n}"}, follow_redirects=False).status_code for n in range(1, 22)
        ]
        assert answers == [302] * 20 + [429]


def test_the_server_writes_no_access_log_of_its_own(idp: FakeIdp, static_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The `request` event of the app is the only request log: an access log line would carry the path and the peer."""
    caplog.set_level(logging.INFO, logger="uvicorn.access")  # a handler is reachable, so uvicorn would write if it were asked to
    with serving(idp, static_dir) as live, httpx2.Client(base_url=live.origin, trust_env=False) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/auth/login?return=/secret-path/", follow_redirects=False).status_code == 302
    assert [record.getMessage() for record in caplog.records if record.name == "uvicorn.access"] == []


# --- headers ---------------------------------------------------------------------------------------------


def request_with_header_bytes(live: Live, size: int, *, finished: bool = True) -> bytes:
    sock = live.connect()
    end = "\r\n\r\n" if finished else ""
    sock.sendall(f"GET /health/live HTTP/1.1\r\nHost: 127.0.0.1:{live.port}\r\nConnection: close\r\nX-Filler: {'a' * size}{end}".encode())
    return read_all(sock, timeout=2)


def test_a_header_block_still_unfinished_over_the_limit_is_a_plain_400_and_the_connection_closes(idp: FakeIdp, static_dir: Path) -> None:
    """What `h11_max_incomplete_event_size` measures is the header block that is still incomplete after a read; a
    block that arrives whole in one read (up to the transport's 256 KiB) is parsed, so the README sends people to
    the reverse proxy for a hard header limit. A block that fits is always served."""
    with serving(idp, static_dir) as live:
        fine = request_with_header_bytes(live, cli.H11_MAX_INCOMPLETE_EVENT_SIZE // 2)
        assert fine.startswith(b"HTTP/1.1 200 ")
        refused = request_with_header_bytes(live, cli.H11_MAX_INCOMPLETE_EVENT_SIZE + 1024, finished=False)
        head, _, body = refused.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 400 ") and b"connection: close" in head.lower()
        assert body == b"Invalid HTTP request received." and b"x-filler" not in refused.lower()
        assert b"server:" not in head.lower()
        assert live.cp.calls == []
        # an unfinished request line of that size is refused the same way
        sock = live.connect()
        sock.sendall(b"GET /" + b"a" * (cli.H11_MAX_INCOMPLETE_EVENT_SIZE + 1024))
        assert read_all(sock, timeout=2).startswith(b"HTTP/1.1 400 ")
        # and the server is unharmed
        assert request_with_header_bytes(live, 10).startswith(b"HTTP/1.1 200 ")


# --- connections -----------------------------------------------------------------------------------------


def test_an_idle_keep_alive_connection_is_closed_by_the_server(idp: FakeIdp, static_dir: Path) -> None:
    with serving(idp, static_dir, overrides={"timeout_keep_alive": 1}) as live:  # 1 s instead of 5 to keep the test short
        sock = live.connect()
        sock.sendall(f"GET /health/live HTTP/1.1\r\nHost: 127.0.0.1:{live.port}\r\n\r\n".encode())
        assert sock.recv(65536).startswith(b"HTTP/1.1 200 ")
        assert is_closed_by_server(sock, timeout=4)


def test_connections_that_never_finish_their_headers_are_not_timed_out_and_fill_the_limit(idp: FakeIdp, static_dir: Path) -> None:
    """The documented gap: uvicorn has no timer for the request line and headers, and `limit_concurrency` counts
    connections. Only a reverse proxy or a firewall can time such clients out (README, "Slow clients"). If a
    future uvicorn adds a header timer, this test fails and the README must be updated."""
    with serving(idp, static_dir, overrides={"timeout_keep_alive": 1, "limit_concurrency": 4}) as live:
        stuck = []
        for _ in range(4):
            sock = live.connect()
            sock.sendall(b"GET /health/live HTTP/1.1\r\nHost: x\r\nX-Unfinished: 1\r\n")  # no blank line, ever
            stuck.append(sock)
        time.sleep(2.5)  # more than twice the keep-alive timeout
        assert not any(is_closed_by_server(sock, timeout=0.05) for sock in stuck)  # all four are still open
        late = live.connect()
        late.sendall(f"GET /health/live HTTP/1.1\r\nHost: 127.0.0.1:{live.port}\r\n\r\n".encode())
        answer = read_all(late, timeout=2)
        assert answer.startswith(b"HTTP/1.1 503 ") and answer.endswith(b"Service Unavailable")  # uvicorn's own plain-text refusal, not the console's problem JSON


# --- the TLS floor ---------------------------------------------------------------------------------------


def client_context(ca_file: Path, *, maximum: ssl.TLSVersion) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=str(ca_file))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # the old protocol constants are deprecated; the test offers them on purpose
        context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        context.maximum_version = maximum
    context.set_ciphers("ALL:@SECLEVEL=0")  # let the client offer old protocols, so a refusal is the server's
    return context


def handshake(port: int, ca_file: Path, *, maximum: ssl.TLSVersion) -> str | None:
    context = client_context(ca_file, maximum=maximum)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
        return tls.version()


def permissive_server_accepts_1_1(ca: TestCa) -> str | None:
    """The control: a stdlib server that allows TLS 1.1 shows that this client really can offer it, so the console's
    refusal below is the server's doing and not a client that never tried."""
    issued = ca.issue("permissive", ["127.0.0.1"])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(issued.cert_file, issued.key_file)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        context.minimum_version = ssl.TLSVersion.TLSv1
    context.set_ciphers("ALL:@SECLEVEL=0")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def accept() -> None:
            connection, _ = listener.accept()
            with connection, context.wrap_socket(connection, server_side=True):
                pass

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        try:
            return handshake(listener.getsockname()[1], ca.ca_file, maximum=OLD)
        finally:
            thread.join(5)


with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    OLD = ssl.TLSVersion.TLSv1_1


def test_tls_listener_accepts_1_2_and_1_3_and_refuses_1_1(idp: FakeIdp, static_dir: Path, test_ca: TestCa) -> None:
    assert permissive_server_accepts_1_1(test_ca) == "TLSv1.1"
    issued = test_ca.issue("console-tls", ["127.0.0.1"])
    with serving(idp, static_dir, tls=issued) as live:
        assert handshake(live.port, test_ca.ca_file, maximum=ssl.TLSVersion.TLSv1_2) == "TLSv1.2"
        assert handshake(live.port, test_ca.ca_file, maximum=ssl.TLSVersion.MAXIMUM_SUPPORTED) in ("TLSv1.2", "TLSv1.3")
        with pytest.raises(ssl.SSLError):
            handshake(live.port, test_ca.ca_file, maximum=OLD)


# --- stopping --------------------------------------------------------------------------------------------


def test_a_stop_cuts_requests_in_flight_after_the_graceful_timeout_and_closes_the_control_plane_client(
    idp: FakeIdp, static_dir: Path
) -> None:
    # The body deadline stays at 30 s: the upload is in flight for the whole test, so the only thing that
    # can end it is the graceful timeout, overridden to 1 s (the real value is 25).
    with serving(idp, static_dir, overrides={"timeout_graceful_shutdown": 1}) as live:
        upload = live.slow_upload()
        idle = live.connect()
        idle.sendall(f"GET /health/live HTTP/1.1\r\nHost: 127.0.0.1:{live.port}\r\n\r\n".encode())
        assert idle.recv(65536).startswith(b"HTTP/1.1 200 ")
        time.sleep(0.3)  # the upload has reached the forwarder
        started = time.monotonic()
        live.server.should_exit = True
        live.thread.join(10)
        stopped_in = time.monotonic() - started
        assert not live.thread.is_alive()
        assert 0.9 < stopped_in < 4  # waited for the in-flight upload for the graceful timeout, not for its 30 s
        assert is_closed_by_server(idle, timeout=1) and is_closed_by_server(upload, timeout=1)
        assert live.app.state.services.plane._http.is_closed  # noqa: SLF001 - the lifespan shutdown ran
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", live.port), timeout=1).close()


def test_an_idle_server_stops_at_once(idp: FakeIdp, static_dir: Path) -> None:
    with serving(idp, static_dir) as live:  # the real graceful timeout (25 s) is never waited for
        idle = live.connect()
        idle.sendall(f"GET /health/live HTTP/1.1\r\nHost: 127.0.0.1:{live.port}\r\n\r\n".encode())
        assert idle.recv(65536).startswith(b"HTTP/1.1 200 ")
        started = time.monotonic()
        live.server.should_exit = True
        live.thread.join(10)
        assert not live.thread.is_alive() and time.monotonic() - started < 2
        assert is_closed_by_server(idle, timeout=1)
