"""The one upstream retry the gateway makes: a bodiless GET, HEAD or OPTIONS
whose reused pooled HTTP/1.1 connection the upstream closed before sending
any byte of a response (README "Upstream retries"). Everything else is never
retried, and the upstream's request count proves it."""

from __future__ import annotations

import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from conftest import backend, make_config
from test_telemetry import sample, scrape_until
from upstreams import StaleKeepAliveServer, free_port

HOST = {"host": "api.localhost"}


def raw_request(gw, method: str, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    """One request with exactly these headers and no body framing at all.
    httpx (and http.client) add `content-length: 0` to a bodiless PUT or
    POST, which would rule out the retry for that reason instead of the
    method."""
    lines = [f"{method} {path} HTTP/1.1", "host: api.localhost", "connection: close"]
    lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as sock:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(body) if body else {}


@pytest.fixture
def stale():
    servers: list[StaleKeepAliveServer] = []

    def make(**kwargs) -> StaleKeepAliveServer:
        server = StaleKeepAliveServer(**kwargs)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


def test_stale_pooled_connection_is_retried_once_on_a_new_connection(start_gateway, stale, port):
    # Every pooled connection is answered once and then closed when the next
    # request arrives on it, so each request after the first reuses a
    # connection the upstream has just closed.
    up = stale()
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c:
        responses = [c.get(f"{gw.url}/api/{i}", headers=HOST) for i in range(6)]
    assert [r.status_code for r in responses] == [200] * 6
    assert [r.json()["path"] for r in responses] == [f"/api/{i}" for i in range(6)]
    # Requests 2..6 reached the upstream twice: once on the stale connection
    # (read, never answered) and once on a new connection (answered).
    assert up.answered == 6
    assert len(up.received) == 11
    assert up.connections == 6

    lines = gw.access_log(until=lambda e: len(e) >= 6)
    assert len(lines) == 6
    assert [line["status"] for line in lines] == [200] * 6
    assert [line["error"] for line in lines] == [None] * 6
    assert [line["upstream_status"] for line in lines] == [200] * 6
    assert "retried" not in lines[0]
    assert [line.get("retried") for line in lines[1:]] == [True] * 5

    text = scrape_until(
        gw, lambda t: sample(t, 'gatewayd_upstream_responses_total{backend="stale",status_class="2xx"}') == 6
    )
    # One sample per final outcome: the failed first tries are not counted.
    assert sample(text, 'gatewayd_upstream_responses_total{backend="stale",status_class="2xx"}') == 6
    assert sample(text, 'gatewayd_upstream_responses_total{backend="stale",status_class="error"}') is None
    assert sample(text, 'gatewayd_requests_total{route="api",status_class="2xx",error="none"}') == 6
    assert sample(text, 'gatewayd_upstream_retries_total{backend="stale"}') == 5


def test_the_retry_is_made_at_most_once(start_gateway, stale, port):
    # The upstream answers only the first two requests it sees, on any
    # connection; every later request is closed unanswered, pooled or new.
    # Two concurrent requests leave (usually) two pooled connections, so the
    # retry of /api/x is likely to reuse the second one, which is what makes
    # a missing "at most once" visible as a third read. Whether the retry
    # lands on a pooled or a new connection, the expected outcome is the
    # same: 502 after exactly two reads.
    up = stale(delay=0.3, answer=10, total=2)
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c, ThreadPoolExecutor(2) as pool:
        warm = list(pool.map(lambda i: c.get(f"{gw.url}/api/warm{i}", headers=HOST), range(2)))
        assert [r.status_code for r in warm] == [200, 200]
        # Lets the gateway return both warm connections to its pool; the
        # outcome does not depend on it.
        time.sleep(0.2)
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_unavailable"
    # Two tries of /api/x; no third.
    assert [path for _, path, _ in up.received].count("/api/x") == 2
    assert up.answered == 2
    lines = gw.access_log(until=lambda e: len(e) >= 3)
    last = next(line for line in lines if line["path"] == "/api/x")
    assert last["status"] == 502
    assert last["error"] == "upstream_unavailable"
    assert last["retried"] is True
    text = scrape_until(
        gw, lambda t: sample(t, 'gatewayd_upstream_responses_total{backend="stale",status_class="error"}') == 1
    )
    assert sample(text, 'gatewayd_upstream_responses_total{backend="stale",status_class="2xx"}') == 2
    assert sample(text, 'gatewayd_upstream_retries_total{backend="stale"}') == 1


def test_fresh_connection_closed_before_answering_is_not_retried(start_gateway, stale, port):
    up = stale(answer=0)
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c:
        for _ in range(3):
            r = c.get(f"{gw.url}/api/x", headers=HOST)
            assert r.status_code == 502
            assert r.json()["code"] == "upstream_unavailable"
    # Each request reached the upstream exactly once, on its own new
    # connection (an unanswered connection is never pooled).
    assert len(up.received) == 3
    assert up.connections == 3
    lines = gw.access_log(until=lambda e: len(e) >= 3)
    assert ["retried" in line for line in lines] == [False] * 3
    text = scrape_until(
        gw, lambda t: sample(t, 'gatewayd_upstream_responses_total{backend="stale",status_class="error"}') == 3
    )
    assert "gatewayd_upstream_retries_total{" not in text


def test_refused_connection_is_502_and_not_retried(start_gateway, port):
    gw = start_gateway(make_config(port, [backend("dead", f"127.0.0.1:{free_port()}")]))
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_unavailable"
    line = gw.access_log()[0]
    assert line["error"] == "upstream_unavailable"
    assert "retried" not in line
    text = scrape_until(
        gw, lambda t: sample(t, 'gatewayd_upstream_responses_total{backend="dead",status_class="error"}') == 1
    )
    assert "gatewayd_upstream_retries_total{" not in text


@pytest.mark.parametrize("method", ["PUT", "POST"])
def test_request_body_sent_on_a_reused_connection_is_never_replayed(start_gateway, stale, port, method):
    # The upstream reads the whole second request, body included, and then
    # resets the reused connection. Pingora's own default would retry the
    # PUT (idempotent, body within the retry buffer); the gateway refuses it
    # on the method, on the body framing and on the body bytes already sent.
    up = stale(mode="reset")
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c:
        first = c.request(method, f"{gw.url}/api/one", headers=HOST, content=b"first-body")
        second = c.request(method, f"{gw.url}/api/two", headers=HOST, content=b"second-body")
    assert first.status_code == 200
    assert second.status_code == 502
    assert second.json()["code"] == "upstream_unavailable"
    # No duplicate: the upstream saw each request exactly once.
    assert up.received == [
        (method, "/api/one", b"first-body"),
        (method, "/api/two", b"second-body"),
    ]
    assert up.connections == 1
    lines = gw.access_log(until=lambda e: len(e) >= 2)
    assert [line["status"] for line in lines] == [200, 502]
    assert ["retried" in line for line in lines] == [False, False]


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_bodiless_write_on_a_stale_connection_is_not_retried(start_gateway, stale, port, method):
    # Only GET, HEAD and OPTIONS are retried: a write is never sent twice,
    # not even a PUT or DELETE that RFC 9110 calls idempotent, and not even
    # with no body and no body framing at all.
    up = stale()
    config = make_config(port, [backend("stale", up.address)])
    config["spec"]["routes"][0]["matches"][0]["methods"].append("DELETE")
    gw = start_gateway(config)
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/one", headers=HOST).status_code == 200
    status, body = raw_request(gw, method, "/api/item/7")
    assert status == 502
    assert body["code"] == "upstream_unavailable"
    assert up.received == [("GET", "/api/one", b""), (method, "/api/item/7", b"")]
    assert up.connections == 1
    lines = gw.access_log(until=lambda e: len(e) >= 2)
    assert [line["status"] for line in lines] == [200, 502]
    assert ["retried" in line for line in lines] == [False, False]


@pytest.mark.parametrize("header", [("content-length", "0"), ("expect", "100-continue")])
def test_get_with_body_framing_or_expect_on_a_stale_connection_is_not_retried(start_gateway, stale, port, header):
    up = stale()
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/one", headers=HOST).status_code == 200
    status, body = raw_request(gw, "GET", "/api/x", dict([header]))
    assert status == 502
    assert body["code"] == "upstream_unavailable"
    assert [path for _, path, _ in up.received] == ["/api/one", "/api/x"]
    assert up.connections == 1
    lines = gw.access_log(until=lambda e: len(e) >= 2)
    assert ["retried" in line for line in lines] == [False, False]


def test_partial_response_head_then_close_is_not_retried(start_gateway, stale, port):
    # The upstream reads the GET on the reused connection, sends the start of
    # a response head and closes. Pingora 0.9.1 marks this ReusedOnly like a
    # close before any byte, but the upstream had started answering, so the
    # request must reach it exactly once.
    up = stale(mode="partial")
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/one", headers=HOST).status_code == 200
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_unavailable"
    assert up.received == [("GET", "/api/one", b""), ("GET", "/api/x", b"")]
    assert up.connections == 1
    lines = gw.access_log(until=lambda e: len(e) >= 2)
    assert [line["status"] for line in lines] == [200, 502]
    assert ["retried" in line for line in lines] == [False, False]
    text = scrape_until(
        gw, lambda t: sample(t, 'gatewayd_upstream_responses_total{backend="stale",status_class="error"}') == 1
    )
    assert "gatewayd_upstream_retries_total{" not in text


def test_stream_request_on_a_stale_connection_is_not_retried(start_gateway, stale, port):
    up = stale()
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/one", headers=HOST).status_code == 200
        r = c.get(f"{gw.url}/api/events", headers={**HOST, "accept": "text/event-stream"})
    assert r.status_code == 502
    assert [path for _, path, _ in up.received] == ["/api/one", "/api/events"]
    assert up.connections == 1
    lines = gw.access_log(until=lambda e: len(e) >= 2)
    assert ["retried" in line for line in lines] == [False, False]
