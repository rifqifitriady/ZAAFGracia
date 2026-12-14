"""The one upstream retry the gateway makes: a reused pooled HTTP/1.1
connection that the upstream closed before answering (README "Upstream
retries"). Everything else is never retried, and the upstream's request
count proves it."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from conftest import backend, make_config
from test_telemetry import sample, scrape_until
from upstreams import StaleKeepAliveServer, free_port

HOST = {"host": "api.localhost"}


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
    # Two concurrent requests leave two answered connections in the pool.
    # The next request reuses one (closed unanswered), and its retry reuses
    # the other (closed unanswered too): it is not tried a third time.
    up = stale(delay=0.3)
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c, ThreadPoolExecutor(2) as pool:
        warm = list(pool.map(lambda i: c.get(f"{gw.url}/api/warm{i}", headers=HOST), range(2)))
        assert [r.status_code for r in warm] == [200, 200]
        assert up.connections == 2
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_unavailable"
    # Two tries of /api/x, both on the pooled connections; no third.
    assert [path for _, path, _ in up.received].count("/api/x") == 2
    assert up.connections == 2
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
    # resets the reused connection. PUT is idempotent and its body fits
    # Pingora's retry buffer, so only the gateway's "no body byte sent"
    # condition keeps it from being sent twice.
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


def test_bodiless_post_on_a_stale_connection_is_not_retried(start_gateway, stale, port):
    # POST is not idempotent: even with no body it is never sent twice.
    up = stale()
    gw = start_gateway(make_config(port, [backend("stale", up.address)]))
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/one", headers=HOST).status_code == 200
        r = c.post(f"{gw.url}/api/two", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_unavailable"
    assert up.received == [("GET", "/api/one", b""), ("POST", "/api/two", b"")]
    assert up.connections == 1
    lines = gw.access_log(until=lambda e: len(e) >= 2)
    assert ["retried" in line for line in lines] == [False, False]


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
