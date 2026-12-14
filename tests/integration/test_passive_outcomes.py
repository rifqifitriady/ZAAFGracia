"""Which upstream answers count for passive health (spec §5): an interim
head (`100 Continue`) is no outcome, so the final `503` after it is counted;
an HTTP/2 stream the upstream resets before the head is a `connect` failure
while the access log keeps `upstream_invalid`."""

from __future__ import annotations

import socket
import threading
import time

import h2.errors
import httpx

from conftest import backend, make_config
from upstreams import H2cServer, free_port

HOST = {"host": "api.localhost"}
# Two counted failures eject for a minute: long enough that no half-open
# period starts during a test.
PASSIVE = {"passive": {"consecutive_failures": 2, "ejection_ms": 60000, "max_ejection_ms": 300000}}


class InterimThen503Server:
    """HTTP/1.1 upstream that answers every request with `100 Continue`
    and then a final `503`, closing the connection."""

    def __init__(self):
        self.port = free_port()
        self.requests = 0
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self._sock.listen(64)
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            self.requests += 1
            conn.sendall(
                b"HTTP/1.1 100 Continue\r\n\r\n"
                b"HTTP/1.1 503 Service Unavailable\r\ncontent-length: 4\r\nconnection: close\r\n\r\ndown"
            )

    def close(self) -> None:
        self._sock.close()


class H2ResetServer(H2cServer):
    """Prior-knowledge h2c upstream that resets every stream with
    `RST_STREAM(INTERNAL_ERROR)` instead of answering it."""

    def _respond(self, h2conn, stream_id: int, headers: dict) -> None:
        h2conn.reset_stream(stream_id, error_code=h2.errors.ErrorCodes.INTERNAL_ERROR)


def with_passive(b: dict) -> dict:
    return {**b, "health": PASSIVE}


def wait_for(done, timeout: float = 20.0):
    """Polls `done()` until it returns something truthy; returns that, or
    the last falsy value on timeout so the caller's assertion fails."""
    deadline = time.monotonic() + timeout
    while True:
        value = done()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(0.05)


def ejections(gw) -> list[dict]:
    return [line for line in gw.lines() if line.get("event") == "endpoint_ejected"]


def test_an_interim_head_is_no_outcome_and_the_final_503_ejects(start_gateway, port):
    up = InterimThen503Server()
    try:
        gw = start_gateway(make_config(port, [with_passive(backend("interim", up.address))]))
        with httpx.Client(timeout=10) as c:
            # The upstream's own 503, twice: each is a counted failure,
            # though a `100 Continue` came first.
            for _ in range(2):
                r = c.get(f"{gw.url}/api/x", headers=HOST)
                assert r.status_code == 503 and r.text == "down"
            ejected = wait_for(lambda: ejections(gw))
            assert [(e["backend"], e["endpoint"], e["reason"], e["cause"]) for e in ejected] == [
                ("interim", up.address, "passive", "status_5xx")
            ]
            # Ejected: refused before any upstream I/O.
            r = c.get(f"{gw.url}/api/x", headers=HOST)
            assert r.status_code == 503 and r.json()["code"] == "no_healthy_upstream"
        assert up.requests == 2
        entries = gw.access_log(until=lambda lines: len(lines) >= 3)
        assert [(e["status"], e["error"]) for e in entries] == [
            (503, None),
            (503, None),
            (503, "no_healthy_upstream"),
        ]
    finally:
        up.close()


def test_an_h2_stream_reset_before_the_head_is_a_connect_failure(start_gateway, port):
    up = H2ResetServer("h2-reset")
    try:
        gw = start_gateway(make_config(port, [with_passive(backend("h2", up.address, protocol="HTTP2"))]))
        with httpx.Client(timeout=10) as c:
            for _ in range(2):
                r = c.get(f"{gw.url}/api/x", headers=HOST)
                assert r.status_code == 502 and r.json()["code"] == "upstream_invalid"
            ejected = wait_for(lambda: ejections(gw))
            assert [(e["backend"], e["reason"], e["cause"]) for e in ejected] == [("h2", "passive", "connect")]
            r = c.get(f"{gw.url}/api/x", headers=HOST)
            assert r.status_code == 503 and r.json()["code"] == "no_healthy_upstream"
        entries = gw.access_log(until=lambda lines: len(lines) >= 3)
        # The access log is unchanged: the reset stays `upstream_invalid`.
        assert [(e["status"], e["error"]) for e in entries] == [
            (502, "upstream_invalid"),
            (502, "upstream_invalid"),
            (503, "no_healthy_upstream"),
        ]
    finally:
        up.close()
