"""Upstream health, ejection and circuit breaker (E3) end to end: passive
outlier detection, active probes, half-open admission, max_ejected_percent,
failover across a route's backends, 503 no_healthy_upstream, reloads, and
that no request is ever replayed (README "Upstream health")."""

from __future__ import annotations

import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from conftest import backend, make_config
from pki import TestCa
from test_telemetry import sample, scrape_until
from upstreams import ControlledServer, HangServer

HOST = {"host": "api.localhost"}

# Fast active probes: every second, and one result flips the state.
FAST_PROBE = {"interval_ms": 1000, "timeout_ms": 500, "unhealthy_threshold": 1, "healthy_threshold": 1, "path": "/healthz"}


@pytest.fixture
def controlled():
    servers: list[ControlledServer] = []

    def make(name: str) -> ControlledServer:
        server = ControlledServer(name)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


def with_health(b: dict, *, active: dict | None = None, passive: dict | None = None, max_ejected_percent: int | None = None) -> dict:
    """`b` (a `conftest.backend`) with a `health` block."""
    health: dict = {}
    if active is not None:
        health["active"] = active
    if passive is not None:
        health["passive"] = passive
    if max_ejected_percent is not None:
        health["max_ejected_percent"] = max_ejected_percent
    b["health"] = health
    return b


def wait_for(predicate, timeout: float = 20.0):
    """Polls `predicate()` until it is truthy or `timeout` passes; returns its last value."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(0.05)


def events(gw, name: str, **match) -> list[dict]:
    """Event lines `name` whose fields equal `match`, in log order."""
    return [line for line in gw.lines() if line.get("event") == name and all(line.get(k) == v for k, v in match.items())]


def gauge(text: str, backend_id: str, endpoint: str) -> float | None:
    return sample(text, f'gatewayd_upstream_endpoint_healthy{{backend="{backend_id}",endpoint="{endpoint}"}}')


def get(client: httpx.Client, gw, path: str) -> httpx.Response:
    return client.get(f"{gw.url}{path}", headers=HOST)


def eject_passively(gw, client: httpx.Client, server: ControlledServer, attempts: int = 40) -> dict:
    """Resets every request `server` gets until an `endpoint_ejected` event names it, then puts it
    back to `ok`; returns that event."""
    before = len(events(gw, "endpoint_ejected", endpoint=server.address))
    server.set("reset")
    for i in range(attempts):
        get(client, gw, f"/api/eject/{i}")
        if wait_for(lambda: len(events(gw, "endpoint_ejected", endpoint=server.address)) > before, timeout=0.3):
            break
    server.set("ok")
    ejected = events(gw, "endpoint_ejected", endpoint=server.address)
    assert len(ejected) > before, f"{server.address} was not ejected"
    return ejected[-1]


def test_partial_failure_with_active_probes_moves_all_traffic_to_the_healthy_endpoints(start_gateway, controlled, port):
    a, b, c = controlled("a"), controlled("b"), controlled("c")
    c.set("down")
    pool = with_health(backend("pool", a.address, b.address, c.address), active=FAST_PROBE)
    gw = start_gateway(make_config(port, [pool]))
    text = scrape_until(gw, lambda t: gauge(t, "pool", c.address) == 0.0)
    assert (gauge(text, "pool", a.address), gauge(text, "pool", b.address), gauge(text, "pool", c.address)) == (1.0, 1.0, 0.0)
    ejected = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=c.address))
    assert ejected[0]["level"] == "warn"
    assert {k: ejected[0][k] for k in ("backend", "reason", "cause")} == {"backend": "pool", "reason": "active", "cause": "connect"}
    assert "ejection_ms" not in ejected[0] and "ejections" not in ejected[0]
    with httpx.Client(timeout=10) as client:
        responses = [get(client, gw, f"/api/{i}") for i in range(30)]
    assert [r.status_code for r in responses] == [200] * 30
    assert {r.json()["upstream"] for r in responses} == {"a", "b"}
    text = scrape_until(gw, lambda t: (sample(t, 'gatewayd_upstream_ejections_total{backend="pool",reason="active"}') or 0) >= 1)
    assert sample(text, 'gatewayd_upstream_ejections_total{backend="pool",reason="active"}') >= 1
    # Probes are not requests: they never show up in the access log or requests_total.
    assert all(line.get("path") != "/healthz" for line in gw.access_log(until=lambda e: len(e) >= 30))
    # The healthy endpoints are probed too (each one's first probe is at a random offset in the
    # first interval, so wait for it).
    assert wait_for(lambda: a.requests("GET", "/healthz") >= 1 and b.requests("GET", "/healthz") >= 1)


def test_partial_failure_with_passive_detection_costs_at_most_consecutive_failures(start_gateway, controlled, port):
    a, b, c = controlled("a"), controlled("b"), controlled("c")
    c.set("down")
    pool = with_health(backend("pool", a.address, b.address, c.address), passive={"consecutive_failures": 3, "ejection_ms": 60000})
    gw = start_gateway(make_config(port, [pool]))
    with httpx.Client(timeout=10) as client:
        statuses = [get(client, gw, f"/api/{i}").status_code for i in range(30)]
    # Round-robin a, b, c: c fails on requests 3, 6 and 9, and the third failure ejects it.
    assert statuses.count(502) == 3, statuses
    assert statuses[9:] == [200] * 21, statuses
    event = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=c.address))[0]
    assert (event["backend"], event["reason"], event["cause"], event["ejections"]) == ("pool", "passive", "connect", 1)
    assert 54000 <= event["ejection_ms"] <= 66000


def test_a_route_fails_over_to_another_backend_and_answers_503_only_when_all_are_down(start_gateway, controlled, port):
    p1, p2, s1 = controlled("p1"), controlled("p2"), controlled("s1")
    primary = with_health(backend("primary", p1.address, p2.address), active=FAST_PROBE)
    secondary = with_health(backend("secondary", s1.address), active=FAST_PROBE)
    gw = start_gateway(make_config(port, [primary, secondary], route_backends=[("primary", 1), ("secondary", 1)]))
    # The primary's probes now get 500: both its endpoints become unhealthy.
    p1.set("status", 500)
    p2.set("status", 500)
    scrape_until(gw, lambda t: gauge(t, "primary", p1.address) == 0.0 and gauge(t, "primary", p2.address) == 0.0)
    with httpx.Client(timeout=10) as client:
        responses = [get(client, gw, f"/api/f{i}") for i in range(20)]
        assert [r.status_code for r in responses] == [200] * 20
        assert {r.json()["upstream"] for r in responses} == {"s1"}
        assert p1.requests(prefix="/api") == 0 and p2.requests(prefix="/api") == 0
        # Now the secondary fails too: every backend of the route is down.
        s1.set("status", 500)
        scrape_until(gw, lambda t: gauge(t, "secondary", s1.address) == 0.0)
        before = s1.requests(prefix="/api")
        refused = [get(client, gw, f"/api/x{i}") for i in range(5)]
    assert [r.status_code for r in refused] == [503] * 5
    assert {r.json()["code"] for r in refused} == {"no_healthy_upstream"}
    # Nothing was sent upstream.
    assert (p1.requests(prefix="/api"), p2.requests(prefix="/api"), s1.requests(prefix="/api")) == (0, 0, before)
    lines = gw.access_log(until=lambda e: sum(1 for line in e if line["error"] == "no_healthy_upstream") >= 5)
    refusals = [line for line in lines if line["error"] == "no_healthy_upstream"]
    assert len(refusals) == 5
    for line in refusals:
        assert line["status"] == 503 and line["upstream"] is None and line["upstream_status"] is None
        assert line["backend_id"] in ("primary", "secondary")
    series = 'gatewayd_requests_total{route="api",status_class="5xx",error="no_healthy_upstream"}'
    text = scrape_until(gw, lambda t: sample(t, series) == 5)
    assert sample(text, series) == 5
    assert sample(text, 'gatewayd_upstream_responses_total{backend="primary",status_class="error"}') is None
    assert sample(text, 'gatewayd_upstream_responses_total{backend="secondary",status_class="error"}') is None


def test_an_unhealthy_endpoint_recovers_after_healthy_threshold_probes(start_gateway, controlled, port):
    a, b = controlled("a"), controlled("b")
    b.set("down")
    probe = {**FAST_PROBE, "healthy_threshold": 2}
    gw = start_gateway(make_config(port, [with_health(backend("pool", a.address, b.address), active=probe)]))
    scrape_until(gw, lambda t: gauge(t, "pool", b.address) == 0.0)
    b.set("ok")
    started = time.monotonic()
    text = scrape_until(gw, lambda t: gauge(t, "pool", b.address) == 1.0)
    assert gauge(text, "pool", b.address) == 1.0
    # Two successful probes about a second apart (interval x U[0.9, 1.1]) take about 3 s; the
    # bound leaves room for a loaded runner.
    assert time.monotonic() - started <= 15.0
    recovered = wait_for(lambda: events(gw, "endpoint_recovered", endpoint=b.address))
    assert recovered[0]["level"] == "info"
    assert (recovered[0]["backend"], recovered[0]["reason"]) == ("pool", "active")
    with httpx.Client(timeout=10) as client:
        assert {get(client, gw, f"/api/{i}").json()["upstream"] for i in range(6)} == {"a", "b"}


def test_a_flapping_endpoint_is_ejected_for_longer_each_time(start_gateway, controlled, port):
    steady, flappy = controlled("steady"), controlled("flappy")
    pool = with_health(
        backend("pool", steady.address, flappy.address),
        passive={"consecutive_failures": 1, "ejection_ms": 1000, "max_ejection_ms": 8000},
    )
    gw = start_gateway(make_config(port, [pool]))
    deadline = time.monotonic() + 20
    toggle_at = time.monotonic()
    broken = False
    with httpx.Client(timeout=10) as client:
        while time.monotonic() < deadline and len(events(gw, "endpoint_ejected", endpoint=flappy.address)) < 3:
            if time.monotonic() >= toggle_at:
                broken = not broken
                flappy.set("reset" if broken else "ok")
                toggle_at += 1.5
            get(client, gw, "/api/flap")
            time.sleep(0.02)
    ejected = events(gw, "endpoint_ejected", endpoint=flappy.address)[:3]
    # Each ejection comes less than max_ejection_ms after the last recovery, so n keeps growing.
    assert [e["ejections"] for e in ejected] == [1, 2, 3], ejected
    for k, e in enumerate(ejected):
        schedule = min(1000 * 2**k, 8000)
        assert round(schedule * 0.9) <= e["ejection_ms"] <= min(round(schedule * 1.1), 8000), ejected


@pytest.mark.parametrize("with_healthy", [True, False])
def test_a_half_open_endpoint_admits_exactly_half_open_requests(start_gateway, controlled, port, with_healthy):
    flaky = controlled("flaky")
    others = [controlled("steady")] if with_healthy else []
    pool = with_health(
        backend("pool", flaky.address, *(s.address for s in others)),
        passive={"consecutive_failures": 1, "ejection_ms": 2000, "half_open_requests": 1},
    )
    # upstream_header_ms exceeds the 4 s answer delay below.
    gw = start_gateway(make_config(port, [pool], limits={"max_in_flight": 128}, timeouts={"upstream_header_ms": 15000}))
    with httpx.Client(timeout=10) as client:
        event = eject_passively(gw, client, flaky)
    # A slow answer keeps the half-open request in flight while the storm arrives.
    flaky.set("ok", delay=4.0)
    time.sleep(event["ejection_ms"] / 1000 + 0.3)
    with httpx.Client(timeout=15, limits=httpx.Limits(max_connections=64)) as client, ThreadPoolExecutor(50) as pool_:
        responses = list(pool_.map(lambda i: get(client, gw, f"/api/storm/{i}"), range(50)))
    assert flaky.requests(prefix="/api/storm") == 1
    statuses = sorted(r.status_code for r in responses)
    if with_healthy:
        assert statuses == [200] * 50
        assert others[0].requests(prefix="/api/storm") == 49
    else:
        assert statuses == [200] + [503] * 49
        assert {r.json()["code"] for r in responses if r.status_code == 503} == {"no_healthy_upstream"}


def test_a_half_open_unit_is_released_at_the_response_head(start_gateway, controlled, port):
    only = controlled("only")
    pool = with_health(backend("pool", only.address), passive={"consecutive_failures": 1, "ejection_ms": 1000, "half_open_requests": 1})
    gw = start_gateway(make_config(port, [pool]))
    with httpx.Client(timeout=10) as client:
        event = eject_passively(gw, client, only)
        time.sleep(event["ejection_ms"] / 1000 + 0.3)
        # The half-open request streams its body slowly and the client reads only the head.
        with client.stream("GET", f"{gw.url}/api/drip?chunks=5&gap_ms=600", headers=HOST) as slow:
            assert slow.status_code == 200
            second = get(client, gw, "/api/after")
            assert second.status_code == 200, second.text
            slow.read()
    assert wait_for(lambda: events(gw, "endpoint_recovered", endpoint=only.address, reason="passive"))


def test_a_client_abort_before_the_head_returns_the_half_open_unit(start_gateway, controlled, port):
    only = controlled("only")
    pool = with_health(backend("pool", only.address), passive={"consecutive_failures": 1, "ejection_ms": 1000, "half_open_requests": 1})
    # upstream_header_ms is far above the test's own timings, so a unit that came back only when the
    # header timeout fired would fail the 5 s bound below.
    gw = start_gateway(make_config(port, [pool], timeouts={"upstream_header_ms": 20000}))
    with httpx.Client(timeout=10) as client:
        event = eject_passively(gw, client, only)
        time.sleep(event["ejection_ms"] / 1000 + 0.3)
        ejections = len(events(gw, "endpoint_ejected", endpoint=only.address))
        # The one half-open request reaches the upstream, which never answers; the client leaves
        # before any response head.
        only.set("hang")
        with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as raw:
            raw.sendall(b"GET /api/abort HTTP/1.1\r\nHost: api.localhost\r\n\r\n")
            assert wait_for(lambda: only.requests(prefix="/api/abort") == 1, timeout=10), "the half-open request never arrived"
        # The aborted request is neither success nor failure: the unit is back, the endpoint is
        # still half-open (not ejected again, not stuck) and the next request is admitted.
        only.set("ok")
        deadline = time.monotonic() + 5
        while True:
            response = get(client, gw, "/api/after")
            if response.status_code == 200 or time.monotonic() >= deadline:
                break
            assert response.json()["code"] == "no_healthy_upstream", response.text
            time.sleep(0.1)
        assert response.status_code == 200, response.text
    assert wait_for(lambda: events(gw, "endpoint_recovered", endpoint=only.address, reason="passive"))
    assert len(events(gw, "endpoint_ejected", endpoint=only.address)) == ejections, "the abort was counted as a failure"
    status, body = gw.admin("GET", "/v1/status")
    assert status == 200
    assert body["upstream_health"] == [{"backend": "pool", "endpoints": 1, "healthy": 1, "half_open": 0, "ejected": 0, "excluded": 0}]


def start_stalled_upload(gw, path: str) -> socket.socket:
    """Opens a `POST path` that declares a 10-byte body and sends only 5 of them: the client stalls
    its upload. The caller reads the answer with `status_of` and closes the socket."""
    raw = socket.create_connection(("127.0.0.1", gw.port), timeout=15)
    raw.sendall(f"POST {path} HTTP/1.1\r\nHost: api.localhost\r\nContent-Length: 10\r\n\r\n12345".encode())
    return raw


def status_of(raw: socket.socket) -> int:
    """The status of the response head read from `raw`, which it then closes."""
    with raw:
        head = b""
        while b"\r\n" not in head:
            chunk = raw.recv(256)
            assert chunk, f"closed before a status line: {head!r}"
            head += chunk
    return int(head.split(b" ", 2)[1])


def stalled_upload(gw, path: str) -> int:
    return status_of(start_stalled_upload(gw, path))


def test_a_client_that_stalls_its_upload_never_ejects_a_healthy_endpoint(start_gateway, controlled, port):
    # The upstream reads the whole declared body before it answers, as most servers do, so a stalled
    # upload outlasts upstream_header_ms and the client gets 504 upstream_timeout. That is the
    # client's doing: neutral for passive health (spec §5), while the same 504 on a complete request
    # still counts.
    only = controlled("only")
    pool = with_health(backend("pool", only.address), passive={"consecutive_failures": 2, "ejection_ms": 1000, "half_open_requests": 1})
    gw = start_gateway(make_config(port, [pool], timeouts={"upstream_header_ms": 1000}))
    # Six stalled uploads, three at a time, so that their outcomes are consecutive: three times what
    # would eject the endpoint if they counted.
    with ThreadPoolExecutor(3) as pool_:
        statuses = list(pool_.map(lambda i: stalled_upload(gw, f"/api/stall/{i}"), range(6)))
    assert statuses == [504] * 6
    entries = gw.access_log(until=lambda e: len(e) >= 6)
    assert sorted((e["path"], e["status"], e["error"]) for e in entries) == [(f"/api/stall/{i}", 504, "upstream_timeout") for i in range(6)]
    assert only.requests(prefix="/api/stall") == 6, "every stalled upload reached the upstream"
    assert not events(gw, "endpoint_ejected"), "a stalled upload ejected a healthy endpoint"
    with httpx.Client(timeout=10) as client:
        assert get(client, gw, "/api/after-stalls").status_code == 200
        # A real upstream timeout on a complete request still counts: two eject the endpoint.
        only.set("hang")
        hung = [client.post(f"{gw.url}/api/hang/{i}", headers=HOST, content=b"0123456789") for i in range(2)]
        assert [r.status_code for r in hung] == [504, 504]
        assert {r.json()["code"] for r in hung} == {"upstream_timeout"}
        event = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=only.address))[0]
        assert (event["reason"], event["cause"], event["ejections"]) == ("passive", "timeout", 1)
        # Half-open: a stalled upload takes the one unit and gives it back without a verdict.
        only.set("ok")
        time.sleep(event["ejection_ms"] / 1000 + 0.3)
        raw = start_stalled_upload(gw, "/api/half-open-stall")
        assert wait_for(lambda: only.requests(prefix="/api/half-open-stall") == 1, timeout=5), "the stalled upload is not the half-open request"
        held = get(client, gw, "/api/while-held")
        assert (held.status_code, held.json()["code"]) == (503, "no_healthy_upstream"), "the stall holds the unit"
        assert status_of(raw) == 504
        after = get(client, gw, "/api/after-half-open")
        assert after.status_code == 200, after.text
    assert wait_for(lambda: events(gw, "endpoint_recovered", endpoint=only.address, reason="passive"))
    assert len(events(gw, "endpoint_ejected", endpoint=only.address)) == 1, "the half-open stall was counted as a failure"


def test_a_refused_connection_counts_for_a_request_with_a_body(start_gateway, controlled, port):
    # The gateway reads a request body only once the upstream connection is open, so a POST whose
    # connection is refused still has its body unread. That is no client's doing: it counts.
    up, down = controlled("up"), controlled("down")
    down.set("down")
    pool = with_health(backend("pool", up.address, down.address), passive={"consecutive_failures": 1, "ejection_ms": 60000})
    gw = start_gateway(make_config(port, [pool]))
    with httpx.Client(timeout=10) as client:
        statuses = [client.post(f"{gw.url}/api/p{i}", headers=HOST, content=b"x" * 100).status_code for i in range(8)]
    # Round-robin up, down: the first failure ejects `down`, and every later POST goes to `up`.
    assert statuses == [200, 502] + [200] * 6, statuses
    ejected = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=down.address))
    assert len(ejected) == 1
    assert (ejected[0]["reason"], ejected[0]["cause"], ejected[0]["ejections"]) == ("passive", "connect", 1)
    assert up.requests("POST", prefix="/api/p") == 7


def test_max_ejected_percent_keeps_the_oldest_ejected_endpoint_in_traffic(start_gateway, controlled, port):
    servers = [controlled(f"e{i}") for i in range(4)]
    pool = with_health(
        backend("pool", *(s.address for s in servers)),
        passive={"consecutive_failures": 1, "ejection_ms": 60000},
        max_ejected_percent=50,
    )
    gw = start_gateway(make_config(port, [pool]))
    with httpx.Client(timeout=10) as client:
        for server in servers[1:]:
            eject_passively(gw, client, server)
        responses = [get(client, gw, f"/api/after/{i}") for i in range(20)]
    # cap = floor(4 x 50 / 100) = 2: of e1, e2, e3 the oldest ejected (e1) takes traffic again.
    assert [r.status_code for r in responses] == [200] * 20
    assert {r.json()["upstream"] for r in responses} == {"e0", "e1"}
    assert servers[2].requests(prefix="/api/after") == 0 and servers[3].requests(prefix="/api/after") == 0
    status, body = gw.admin("GET", "/v1/status")
    assert status == 200
    assert body["upstream_health"] == [{"backend": "pool", "endpoints": 4, "healthy": 1, "half_open": 0, "ejected": 3, "excluded": 2}]
    text = gw.metrics()
    assert gauge(text, "pool", servers[1].address) == 0.0, "returned by the cap, still reported unhealthy"
    assert gauge(text, "pool", servers[0].address) == 1.0


def test_post_and_patch_are_never_replayed(start_gateway, controlled, port):
    broken, healthy = controlled("broken"), controlled("healthy")
    broken.set("reset")
    config = make_config(port, [with_health(backend("pool", broken.address, healthy.address), passive={"consecutive_failures": 3, "ejection_ms": 60000})])
    config["spec"]["routes"][0]["matches"][0]["methods"].append("PATCH")
    gw = start_gateway(config)
    results = []
    with httpx.Client(timeout=10) as client:
        for i in range(12):
            # POST, POST, PATCH, PATCH, ...: round-robin sends both methods to the resetting endpoint.
            method = "POST" if (i // 2) % 2 == 0 else "PATCH"
            response = client.request(method, f"{gw.url}/api/w{i}", headers=HOST, content=b"x" * 100)
            results.append((method, f"/api/w{i}", response.status_code))
    failed = [(m, p) for m, p, s in results if s == 502]
    assert len(failed) == 3 and {m for m, _ in failed} == {"POST", "PATCH"}, results
    for method, path, status in results:
        if status == 502:
            # Reached the resetting endpoint once, and never the healthy one.
            assert (broken.requests(method, path), healthy.requests(method, path)) == (1, 0), path
        else:
            assert status == 200
            assert (broken.requests(method, path), healthy.requests(method, path)) == (0, 1), path
    last_failure = max(i for i, (_, _, s) in enumerate(results) if s == 502)
    assert all(s == 200 for _, _, s in results[last_failure + 1:]), results
    # Both ejected: refused before anything is sent. A request that meets a pooled connection
    # the reset kills is the stale-connection case: 502, neutral, so allow a few extra.
    healthy.set("reset")
    with httpx.Client(timeout=10) as client:
        for i in range(8):
            client.post(f"{gw.url}/api/h{i}", headers=HOST, content=b"y")
        assert wait_for(lambda: events(gw, "endpoint_ejected", endpoint=healthy.address))
        before = (broken.requests(), healthy.requests())
        refused = [client.request(m, f"{gw.url}/api/z{i}", headers=HOST, content=b"z") for i, m in enumerate(["POST", "PATCH"] * 2)]
    assert [r.status_code for r in refused] == [503] * 4
    assert {r.json()["code"] for r in refused} == {"no_healthy_upstream"}
    assert (broken.requests(), healthy.requests()) == before


def test_a_hanging_endpoint_is_marked_unhealthy_without_delaying_other_probes(start_gateway, controlled, port):
    slow, steady = controlled("slow"), controlled("steady")
    slow.set("hang")
    steady.set("down")
    probe = {"interval_ms": 1000, "timeout_ms": 1000, "unhealthy_threshold": 1, "healthy_threshold": 1, "path": "/healthz"}
    gw = start_gateway(
        make_config(
            port,
            [with_health(backend("slow", slow.address), active=probe), with_health(backend("steady", steady.address), active=probe)],
        )
    )
    scrape_until(gw, lambda t: gauge(t, "slow", slow.address) == 0.0 and gauge(t, "steady", steady.address) == 0.0)
    ejected = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=slow.address))
    assert ejected[0]["cause"] == "timeout"
    steady.set("ok")
    started = time.monotonic()
    scrape_until(gw, lambda t: gauge(t, "steady", steady.address) == 1.0)
    # About 1 s (the interval, jittered) if the hanging probes delay nothing; the hanging endpoint
    # holds its probes for 1 s each. The bound is loose for a loaded runner.
    assert time.monotonic() - started <= 10.0, "the hanging probes did not delay the other backend's schedule"
    count_series = 'gatewayd_upstream_probe_duration_seconds_count{backend="slow"}'
    text = scrape_until(gw, lambda t: (sample(t, count_series) or 0) >= 2)
    count = sample(text, count_series)
    total = sample(text, 'gatewayd_upstream_probe_duration_seconds_sum{backend="slow"}')
    assert total / count == pytest.approx(1.0, abs=0.01), "a timed-out probe is observed at its timeout"
    assert sample(text, 'gatewayd_upstream_probes_total{backend="slow",result="failure"}') >= 2
    assert slow.max_hangs <= 1, "probes of one endpoint never overlap"


def test_at_most_64_probes_run_at_once(start_gateway, echo, port):
    """Counts the connections held open before any probe can time out. The hanging server notices a
    close only when it reads it, so once a timed-out probe frees its slot and another connects, the
    server can count both for a moment; no slot is freed inside the window observed here."""
    hang = HangServer()
    try:
        # The longest interval the config allows; a timeout cannot exceed it. Every endpoint probes
        # for the first time at a random moment within the interval, and a probe holds its slot for
        # the whole timeout, so nothing is released before one interval has passed.
        interval = 30.0
        probe = {"interval_ms": 30_000, "timeout_ms": 30_000, "unhealthy_threshold": 1, "path": "/healthz"}
        many = [with_health(backend(f"b{i}", hang.address), active=probe) for i in range(100)]
        # Taken before the gateway starts: a lower bound of the time that has passed since the first probe.
        before_start = time.monotonic()
        gw = start_gateway(make_config(port, [backend("good", echo().address), *many]))
        # By 0.85 intervals about 85 of the 100 endpoints have asked for a probe, so the bound is what
        # keeps the rest waiting.
        assert wait_for(lambda: hang.max_open >= 64, timeout=0.8 * interval)
        time.sleep(max(0.0, before_start + 0.85 * interval - time.monotonic()))
        observed = hang.max_open
        assert time.monotonic() < before_start + interval, "the observation came after a probe could have timed out"
        assert observed == 64, observed
        # The gateway keeps serving while every probe slot is taken.
        with httpx.Client(timeout=10) as client:
            assert get(client, gw, "/api/x").status_code == 200
    finally:
        hang.close()


def p99(samples: list[float]) -> float:
    ordered = sorted(samples)
    return ordered[max(0, int(len(ordered) * 0.99) - 1)]


def route_latencies(gw, n: int = 300) -> list[float]:
    latencies = []
    with httpx.Client(timeout=10) as client:
        get(client, gw, "/api/warm")
        for i in range(n):
            started = time.perf_counter()
            response = get(client, gw, f"/api/{i}")
            latencies.append(time.perf_counter() - started)
            assert response.status_code == 200, response.text
    return latencies


def test_a_fully_ejected_backend_with_hanging_probes_does_not_starve_a_healthy_route(start_gateway, echo, port):
    up = echo()
    hang = HangServer()
    try:
        gw = start_gateway(make_config(port, [backend("good", up.address)]))
        baseline = p99(route_latencies(gw))
        # Route B on a backend of 64 endpoints that all hang: their probes hold every probe slot.
        probe = {"interval_ms": 5000, "timeout_ms": 5000, "unhealthy_threshold": 1, "path": "/healthz"}
        config = make_config(port, [backend("good", up.address), with_health(backend("bad", *([hang.address] * 64)), active=probe)])
        route_b = json.loads(json.dumps(config["spec"]["routes"][0]))
        route_b["id"] = "b"
        route_b["matches"][0]["path"]["value"] = "/b"
        route_b["action"]["backend_refs"] = [{"backend_id": "bad", "weight": 1}]
        config["spec"]["routes"].append(route_b)
        gw.write_config(config)
        assert gw.admin("POST", "/v1/reload")[0] == 200
        expected = [{"backend": "bad", "endpoints": 64, "healthy": 0, "half_open": 0, "ejected": 64, "excluded": 64}]
        assert wait_for(lambda: gw.admin("GET", "/v1/status")[1]["upstream_health"] == expected, timeout=60)
        # Equal addresses share one gauge row: the number of usable endpoints among them.
        assert gauge(gw.metrics(), "bad", hang.address) == 0.0
        stop = threading.Event()
        refused: list[int] = []

        def hammer() -> None:
            with httpx.Client(timeout=10) as client:
                while not stop.is_set():
                    refused.append(client.get(f"{gw.url}/b/x", headers=HOST).status_code)

        thread = threading.Thread(target=hammer, daemon=True)
        thread.start()
        try:
            after = p99(route_latencies(gw))
        finally:
            stop.set()
            thread.join(timeout=10)
        assert refused and set(refused) == {503}
        # 2x the baseline, plus 5 ms for scheduler noise on CI.
        assert after <= 2 * baseline + 0.005, f"p99 {after * 1000:.1f} ms, baseline {baseline * 1000:.1f} ms"
        assert hang.max_open <= 64
    finally:
        hang.close()


@pytest.mark.parametrize("case", ["untrusted_ca", "wrong_name", "trusted"])
def test_probes_verify_the_upstream_certificate_and_name(start_gateway, echo, ca, tmp_path, port, case):
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    trust = TestCa(tmp_path, name="Other CA").ca_file if case == "untrusted_ca" else ca.ca_file
    name = "other.upstream.test" if case == "wrong_name" else "echo.upstream.test"
    tls = {"enabled": True, "server_name": name, "ca_file": str(trust)}
    # A TCP+TLS probe for the failing cases, an HTTP probe over TLS for the trusted one.
    probe = {"interval_ms": 1000, "timeout_ms": 1000, "unhealthy_threshold": 1, **({"path": "/healthz"} if case == "trusted" else {})}
    gw = start_gateway(make_config(port, [with_health(backend("secure", up.address, tls=tls), active=probe)]))
    # No request traffic at all: only the probes see the certificate.
    if case == "trusted":
        text = scrape_until(gw, lambda t: (sample(t, 'gatewayd_upstream_probes_total{backend="secure",result="success"}') or 0) >= 2)
        assert gauge(text, "secure", up.address) == 1.0
        assert not events(gw, "endpoint_ejected")
    else:
        text = scrape_until(gw, lambda t: gauge(t, "secure", up.address) == 0.0)
        assert gauge(text, "secure", up.address) == 0.0
        ejected = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=up.address))
        assert (ejected[0]["reason"], ejected[0]["cause"]) == ("active", "tls")
    assert gw.access_log(until=lambda e: False, timeout=0.5) == []


def test_an_http2_backend_is_probed_over_h2c(start_gateway, h2c_server, port):
    pool = with_health(backend("h2", h2c_server.address, protocol="HTTP2"), active=FAST_PROBE)
    gw = start_gateway(make_config(port, [pool]))
    text = scrape_until(gw, lambda t: (sample(t, 'gatewayd_upstream_probes_total{backend="h2",result="success"}') or 0) >= 2)
    assert gauge(text, "h2", h2c_server.address) == 1.0


def test_reload_keeps_ejection_state_unless_the_health_block_changes(start_gateway, controlled, port):
    a, b = controlled("a"), controlled("b")
    config = make_config(port, [with_health(backend("pool", a.address, b.address), passive={"consecutive_failures": 1, "ejection_ms": 60000})])
    gw = start_gateway(config)
    with httpx.Client(timeout=10) as client:
        eject_passively(gw, client, b)
        # Only a weight and a route change: the ejection survives, with no state_reset.
        changed = json.loads(json.dumps(config))
        changed["spec"]["backends"][0]["endpoints"][0]["weight"] = 3
        changed["spec"]["routes"][0]["matches"][0]["methods"].append("DELETE")
        gw.write_config(changed)
        assert gw.admin("POST", "/v1/reload")[0] == 200
        assert {get(client, gw, f"/api/k{i}").json()["upstream"] for i in range(8)} == {"a"}
        assert not events(gw, "state_reset", kind="upstream_health")
        assert gw.admin("GET", "/v1/status")[1]["upstream_health"][0]["ejected"] == 1
        # A changed passive block resets both endpoints of the backend; b takes traffic again.
        reset = json.loads(json.dumps(changed))
        reset["spec"]["backends"][0]["health"]["passive"]["ejection_ms"] = 59000
        gw.write_config(reset)
        assert gw.admin("POST", "/v1/reload")[0] == 200
        assert wait_for(lambda: len(events(gw, "state_reset", kind="upstream_health")) >= 2)
        lines = events(gw, "state_reset", kind="upstream_health")
        assert sorted(line["endpoint"] for line in lines) == sorted([a.address, b.address])
        assert {line["id"] for line in lines} == {"pool"} and {line["level"] for line in lines} == {"info"}
        assert "b" in {get(client, gw, f"/api/r{i}").json()["upstream"] for i in range(8)}


def test_removing_a_backend_stops_its_probes_once_the_old_generation_drained(start_gateway, echo, controlled, port):
    up, watched = echo(), controlled("watched")
    gw = start_gateway(make_config(port, [backend("good", up.address), with_health(backend("watched", watched.address), active=FAST_PROBE)]))
    assert wait_for(lambda: watched.requests("GET", "/healthz") >= 2)
    gw.write_config(make_config(port, [backend("good", up.address)]))
    assert gw.admin("POST", "/v1/reload")[0] == 200
    # Generation 1 is pinned by nothing, so the janitor drops it within a tick.
    assert wait_for(lambda: events(gw, "generation_drained", generation=1))
    time.sleep(1.0)
    count = watched.requests("GET", "/healthz")
    time.sleep(3.0)
    assert watched.requests("GET", "/healthz") == count, "probes stopped within 1 s of the drain"
