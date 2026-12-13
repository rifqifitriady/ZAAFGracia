"""Resource protection and the best-effort total deadline (V7)."""

from __future__ import annotations

import time

import httpx

from conftest import backend, make_config

HOST = {"host": "api.localhost"}


def wait_until(check, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, message
        time.sleep(0.1)


def access_line(gw, path: str) -> dict:
    """The access-log line of `path`; the log is written by a background
    thread, so wait for it."""
    entries = gw.access_log(until=lambda entries: any(e["path"] == path for e in entries))
    return next(e for e in entries if e["path"] == path)


def test_total_deadline_before_headers_is_504(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], timeouts={"total_ms": 600}))
    started = time.monotonic()
    r = httpx.get(f"{gw.url}/api/slow", headers=HOST, timeout=10)  # upstream answers after 1.5 s
    elapsed = time.monotonic() - started
    assert r.status_code == 504
    assert r.json()["code"] == "deadline_exceeded"
    assert elapsed < 1.4
    assert access_line(gw, "/api/slow")["deadline_exceeded"] is True


def test_route_total_timeout_overrides_the_global_one(start_gateway, echo, port):
    up = echo()
    config = make_config(
        port, [backend("echo", up.address)], timeouts={"total_ms": 0}, route_total_timeout_ms=600
    )
    gw = start_gateway(config)
    assert httpx.get(f"{gw.url}/api/slow", headers=HOST, timeout=10).status_code == 504


def test_total_deadline_after_headers_closes_within_the_overshoot_bound(start_gateway, echo, port):
    """Headers are sent at once, then chunks every 400 ms. The deadline (800 ms)
    is checked before each chunk, so the body is cut; the bound is the
    deadline plus the upstream read timeout (1000 ms)."""
    up = echo()
    gw = start_gateway(
        make_config(
            port,
            [backend("echo", up.address)],
            timeouts={"total_ms": 800, "upstream_header_ms": 1000},
        )
    )
    started = time.monotonic()
    received = b""
    with httpx.Client(timeout=10) as c:
        with c.stream("GET", f"{gw.url}/api/drip?chunks=10&gap_ms=400", headers=HOST) as r:
            assert r.status_code == 200
            try:
                for chunk in r.iter_bytes():
                    received += chunk
            except httpx.HTTPError:
                pass  # the gateway closed the connection mid-body
    elapsed = time.monotonic() - started
    assert b"chunk-9" not in received
    assert elapsed < 0.8 + 1.0 + 1.0  # deadline + read timeout + slack
    assert access_line(gw, "/api/drip")["deadline_exceeded"] is True


def test_streams_are_exempt_from_the_total_deadline(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], timeouts={"total_ms": 500}))
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/events?gap_ms=400", headers={**HOST, "accept": "text/event-stream"})
    assert r.status_code == 200
    assert "data: three" in r.text
