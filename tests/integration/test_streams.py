"""WebSocket and SSE through the gateway (spec section 3.3 and 3.5)."""

from __future__ import annotations

import os
import socket
import time

import httpx
import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from conftest import STREAM_TIMEOUTS, backend, make_config

HOST = {"host": "api.localhost"}


def ws_connect(gw, path: str = "/api/ws"):
    sock = socket.create_connection(("127.0.0.1", gw.port), timeout=5)
    # No keepalive pings (they would reset the idle timer) and no compression
    # (payload sizes must reach the gateway as sent).
    return connect(
        f"ws://api.localhost:{gw.port}{path}",
        sock=sock,
        ping_interval=None,
        compression=None,
        open_timeout=5,
    )


def test_websocket_echo_survives_an_idle_gap_longer_than_upstream_header_ms(start_gateway, ws_upstream, port):
    gw = start_gateway(make_config(port, [backend("ws", ws_upstream.address)], timeouts=STREAM_TIMEOUTS))
    with ws_connect(gw) as ws:
        ws.send("first")
        assert ws.recv(timeout=5) == "first"
        time.sleep(1.2)
        ws.send("second")
        assert ws.recv(timeout=5) == "second"


def test_websocket_traffic_is_not_capped_by_max_body_bytes(start_gateway, ws_upstream, port):
    gw = start_gateway(
        make_config(
            port,
            [backend("ws", ws_upstream.address)],
            timeouts=STREAM_TIMEOUTS,
            limits={"max_body_bytes": 4096},
        )
    )
    with ws_connect(gw) as ws:
        for _ in range(10):
            message = os.urandom(1000)
            ws.send(message)
            assert ws.recv(timeout=5) == message


def test_websocket_closes_after_stream_idle_ms(start_gateway, ws_upstream, port):
    gw = start_gateway(make_config(port, [backend("ws", ws_upstream.address)], timeouts=STREAM_TIMEOUTS))
    with ws_connect(gw) as ws:
        ws.send("hello")
        assert ws.recv(timeout=5) == "hello"
        started = time.monotonic()
        with pytest.raises((ConnectionClosed, TimeoutError)):
            ws.recv(timeout=10)
        elapsed = time.monotonic() - started
    assert 2.0 <= elapsed < 8.0, elapsed
    assert ws_upstream.closed.wait(5)


def sse_chunks(gw, accept: str | None):
    """Yields (seconds since request, chunk) for one /api/events response."""
    headers = dict(HOST)
    if accept:
        headers["accept"] = accept
    started = time.monotonic()
    with httpx.Client(timeout=10) as c, c.stream("GET", f"{gw.url}/api/events", headers=headers) as r:
        assert r.status_code == 200
        for chunk in r.iter_raw():
            yield time.monotonic() - started, chunk


def test_sse_streams_events_as_they_arrive(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], timeouts=STREAM_TIMEOUTS))
    received = b""
    first_at = None
    for at, chunk in sse_chunks(gw, "text/event-stream"):
        received += chunk
        if first_at is None and b"data: one" in received:
            first_at = at
    # `one` arrives before the upstream's first 1.2 s pause ends...
    assert first_at is not None and first_at < 1.0, first_at
    # ...and the 1.2 s gaps (longer than upstream_header_ms) do not cut the stream.
    assert received == b"data: one\n\ndata: two\n\ndata: three\n\n"


def test_sse_without_event_stream_accept_keeps_the_short_read_timeout(start_gateway, echo, port):
    """Stream detection is by request: a plain GET for the same resource is
    still bounded by upstream_header_ms between reads (documented)."""
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], timeouts=STREAM_TIMEOUTS))
    received = b""
    with pytest.raises(httpx.HTTPError):
        for _, chunk in sse_chunks(gw, None):
            received += chunk
    assert b"data: one" in received and b"data: two" not in received
