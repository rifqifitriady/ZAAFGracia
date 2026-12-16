"""Metrics endpoint, access-log fields, log levels and redaction (V7)."""

from __future__ import annotations

import copy
import json
import re
import socket
import subprocess
import time

import httpx
import pytest

from conftest import backend, gatewayd_bin, make_config
from test_lua import SLOW, set_header, with_plugin, write_bundle
from test_policy import get, jwks, jwt_policy, limit_policy, policy_config, signing_key, trust, wait_for  # noqa: F401
from upstreams import free_port

HOST = {"host": "api.localhost"}
CANARY = "canary-7f3a9c41d2"


def sample(text: str, series: str) -> float | None:
    """Value of one exact series line (`name{labels}`) in a scrape."""
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def scrape_until(gw, done, timeout: float = 20.0) -> str:
    """Scrapes until `done(text)` holds; on timeout returns the last scrape
    and the caller's assertions fail."""
    deadline = time.monotonic() + timeout
    while True:
        text = gw.metrics()
        if done(text) or time.monotonic() >= deadline:
            return text
        time.sleep(0.05)


def test_metrics_count_requests_by_route_class_and_error(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/a", headers=HOST).status_code == 200
        assert c.get(f"{gw.url}/api/b", headers=HOST).status_code == 200
        assert c.get(f"{gw.url}/nope", headers=HOST).status_code == 404
    # logging() runs after the response is sent: poll until all three landed.
    text = scrape_until(
        gw,
        lambda t: sample(t, 'gatewayd_request_duration_seconds_count{route="api"}') == 2
        and sample(t, 'gatewayd_request_duration_seconds_count{route="_none"}') == 1,
    )
    assert sample(text, 'gatewayd_requests_total{route="api",status_class="2xx",error="none"}') == 2
    assert sample(text, 'gatewayd_requests_total{route="_none",status_class="4xx",error="no_route"}') == 1
    assert sample(text, 'gatewayd_request_duration_seconds_count{route="api"}') == 2
    assert sample(text, 'gatewayd_stage_duration_seconds_count{stage="pre_upstream"}') == 2
    assert sample(text, 'gatewayd_upstream_response_seconds_count{backend="echo"}') == 2
    assert sample(text, "gatewayd_generation") == 1
    assert sample(text, "gatewayd_in_flight") == 0
    assert sample(text, "gatewayd_access_log_dropped_total") == 0
    assert re.search(r'^gatewayd_build_info\{version="[^"]+"\} 1$', text, re.M)


def test_metrics_endpoint_answers_get_metrics_only(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with httpx.Client(timeout=10) as c:
        post = c.post(gw.metrics_url)
        assert post.status_code == 405
        assert post.headers["allow"] == "GET"
        assert c.get(gw.metrics_url.replace("/metrics", "/other")).status_code == 404
        ok = c.get(gw.metrics_url)
        assert ok.headers["content-type"].startswith("text/plain; version=0.0.4")


def test_access_log_lines_have_schema_1_fields(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    body = b"x" * 1234
    with httpx.Client(timeout=10) as c:
        r = c.post(f"{gw.url}/api/items", headers=HOST, content=body)
    assert r.status_code == 200
    line = next(l for l in gw.access_log() if l["path"] == "/api/items")
    assert line["schema"] == 1
    assert line["protocol"] == "http/1.1"
    assert line["tls"] is False
    assert line["client_ip"] == "127.0.0.1"
    # E1a: the TCP peer is always logged; the E1 fields appear only when due.
    assert line["peer_ip"] == "127.0.0.1"
    assert "client_ip_fallback" not in line and "cors" not in line
    assert line["bytes_in"] == len(body)
    assert line["bytes_out"] == len(r.content)
    assert line["upstream_status"] == 200
    assert line["upstream_ms"] >= 0
    assert line["stage_ms"]["pre_upstream"] >= 0
    assert line["route_id"] == "api" and line["backend_id"] == "echo"
    assert line["deadline_exceeded"] is False
    assert line["policy"] is None and line["plugin"] is None


def test_access_log_reports_http_1_0(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as conn:
        conn.sendall(b"GET /api/old HTTP/1.0\r\nhost: api.localhost\r\n\r\n")
        reply = b""
        while chunk := conn.recv(65536):
            reply += chunk
    assert reply.startswith(b"HTTP/1."), reply[:80]
    lines = gw.access_log(until=lambda entries: any(e["path"] == "/api/old" for e in entries))
    line = next(e for e in lines if e["path"] == "/api/old")
    assert line["protocol"] == "http/1.0"


def test_warn_level_logs_only_non_success(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], telemetry={"log_level": "warn"}))
    with httpx.Client(timeout=10) as c:
        c.get(f"{gw.url}/api/ok", headers=HOST)
        c.get(f"{gw.url}/nope", headers=HOST)
    paths = [line["path"] for line in gw.access_log()]
    assert paths == ["/nope"]
    # Startup and readiness are never filtered.
    assert gw.event("ready")


def test_error_level_logs_only_gateway_5xx(start_gateway, echo, port):
    config = make_config(
        port,
        [backend("dead", f"127.0.0.1:{free_port()}")],  # nothing listens: refused
        telemetry={"log_level": "error"},
    )
    gw = start_gateway(config)
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/x", headers=HOST).status_code == 502
        assert c.get(f"{gw.url}/nope", headers=HOST).status_code == 404
    errors = [line["error"] for line in gw.access_log()]
    assert errors == ["upstream_unavailable"]


def test_credentials_never_reach_logs_or_metrics(start_gateway, echo, port):
    up = echo()
    config = make_config(
        port,
        [backend("echo", up.address), backend("dead", f"127.0.0.1:{free_port()}")],  # nothing listens
        telemetry={"log_level": "debug"},
    )
    down = copy.deepcopy(config["spec"]["routes"][0])
    down["id"] = "down"
    down["matches"][0]["path"]["value"] = "/down"
    down["action"]["backend_refs"] = [{"backend_id": "dead", "weight": 1}]
    config["spec"]["routes"].append(down)
    gw = start_gateway(config)
    secrets = {"authorization": f"Bearer {CANARY}", "x-api-key": CANARY, "cookie": f"s={CANARY}"}
    with httpx.Client(timeout=10) as c:
        ok = c.post(f"{gw.url}/api/items?token={CANARY}", headers={**HOST, **secrets}, content=CANARY.encode())
        assert ok.status_code == 200
        assert c.get(f"{gw.url}/nope?token={CANARY}", headers={**HOST, **secrets}).status_code == 404
        # Pingora logs the failed proxy attempt with the request line
        # (`GET /down/x?token=...`): the sink must keep only level and target.
        assert c.get(f"{gw.url}/down/x?token={CANARY}", headers={**HOST, **secrets}).status_code == 502
        big = CANARY.encode() * (1048576 // len(CANARY) + 1)  # over max_body_bytes
        assert c.post(f"{gw.url}/api/up?token={CANARY}", headers={**HOST, **secrets}, content=big).status_code == 413
    # Wait until every request is logged and Pingora's own line arrived, so
    # the absence checks below run on the complete log.
    assert len(gw.access_log(until=lambda entries: len(entries) >= 4)) == 4
    deadline = time.monotonic() + 20
    while not any(line.get("event") == "pingora" for line in gw.lines()):
        assert time.monotonic() < deadline, "no pingora line: the sink was not exercised"
        time.sleep(0.05)
    # A reload of a file that carries the canary in an invalid value: the
    # answer, the reload event and /v1/status name codes and pointers only.
    bad = copy.deepcopy(config)
    bad["spec"]["backends"][0]["endpoints"][0]["address"] = f"{CANARY}:not-a-port"
    gw.write_config(bad)
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 422, body
    assert CANARY not in json.dumps(body)
    status, body = gw.admin("GET", "/v1/status")
    assert status == 200 and body["last_reload"]["result"] == "invalid", body
    assert CANARY not in json.dumps(body)
    deadline = time.monotonic() + 20
    while not any(line.get("event") == "reload" for line in gw.lines()):
        assert time.monotonic() < deadline, "no reload line"
        time.sleep(0.05)
    assert CANARY not in gw.log_path.read_text()
    assert CANARY not in gw.metrics()


def test_active_streams_gauge_follows_open_streams(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    url = f"{gw.url}/api/events?gap_ms=1500"
    with httpx.Client(timeout=10) as c:
        with c.stream("GET", url, headers={**HOST, "accept": "text/event-stream"}) as r:
            lines = r.iter_lines()  # keep a reference: dropping it closes the stream
            next(lines)  # first event arrived: the stream is open
            assert sample(gw.metrics(), "gatewayd_active_streams") == 1
    deadline = time.monotonic() + 10
    while sample(gw.metrics(), "gatewayd_active_streams") != 0:
        assert time.monotonic() < deadline, "active_streams did not return to 0"
        time.sleep(0.1)


def test_busy_metrics_address_fails_startup(tmp_path, echo, port):
    up = echo()
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    held.listen()
    config = make_config(
        port,
        [backend("echo", up.address)],
        telemetry={"metrics_address": f"127.0.0.1:{held.getsockname()[1]}"},
    )
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    out = subprocess.run(
        [str(gatewayd_bin()), "serve", "--config", str(path), "--output", "json"],
        capture_output=True,
        timeout=30,
    )
    held.close()
    assert out.returncode == 3, out.stderr
    error = json.loads(out.stdout)["errors"][0]
    assert error["code"] == "METRICS_UNAVAILABLE"
    assert error["pointer"] == "/spec/telemetry/metrics_address"


def test_metrics_off_loopback_is_warned(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(
        make_config(port, [backend("echo", up.address)], telemetry={"metrics_address": "0.0.0.0:0"})
    )
    warnings = [line for line in gw.lines() if line.get("code") == "METRICS_EXPOSED"]
    assert len(warnings) == 1


def entries(gw, **fields):
    """Access-log entries whose fields equal `fields`, polled until one exists."""
    match = lambda lines: [l for l in lines if all(l.get(k) == v for k, v in fields.items())]
    return match(gw.access_log(until=lambda lines: bool(match(lines))))


def test_jwt_outcomes_reach_metrics_and_the_access_log(start_gateway, echo, port, jwks, trust, signing_key):
    config = policy_config(port, echo().address, [jwt_policy(jwks.url)], ["jwt"])
    gw = start_gateway(config, env=trust)
    token = signing_key.token("alice")
    wait_for(lambda: get(gw, token).status_code == 200)

    allowed = entries(gw, status=200, policy="allowed")
    assert allowed[-1]["jwt_policy"] == "jwt"

    assert get(gw).status_code == 401  # no token
    assert get(gw, "not-a-jwt").status_code == 401
    rejected = entries(gw, status=401, policy="auth_rejected")
    assert rejected[-1]["jwt_policy"] is None
    text = scrape_until(
        gw,
        lambda t: sample(t, 'gatewayd_auth_rejections_total{route="api",reason="missing"}') == 1
        and sample(t, 'gatewayd_auth_rejections_total{route="api",reason="invalid"}') == 1,
    )
    assert sample(text, 'gatewayd_auth_rejections_total{route="api",reason="missing"}') == 1
    assert sample(text, 'gatewayd_auth_rejections_total{route="api",reason="invalid"}') == 1

    # The JWKS was fetched; its age is read at scrape time.
    age = sample(text, 'gatewayd_jwks_age_seconds{policy="jwt"}')
    assert age is not None and 0 <= age < 300 + 5


def test_jwks_age_is_absent_before_the_first_fetch_and_unavailable_is_logged(start_gateway, echo, port, ca):
    # Nothing listens on this URL: keys never load, the route fails closed.
    config = policy_config(port, echo().address, [jwt_policy(f"https://localhost:{free_port()}/jwks")], ["jwt"])
    gw = start_gateway(config)
    assert get(gw, "x.y.z").status_code == 503
    assert entries(gw, status=503, policy="unavailable")
    assert 'gatewayd_jwks_age_seconds{' not in gw.metrics()


def test_rate_limited_requests_are_counted_by_route(start_gateway, echo, port):
    config = policy_config(port, echo().address, [limit_policy("ip", "client_ip", 1, 1)], ["ip"])
    gw = start_gateway(config)
    statuses = [get(gw).status_code for _ in range(6)]
    limited = statuses.count(429)
    assert limited >= 1 and statuses[0] == 200
    assert entries(gw, status=429, policy="rate_limited")
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_rate_limited_total{route="api"}') == limited)
    assert sample(text, 'gatewayd_rate_limited_total{route="api"}') == limited
    assert entries(gw, status=200, policy="allowed")


def test_plugin_outcomes_reach_metrics_and_the_access_log(start_gateway, echo, port, tmp_path):
    write_bundle(tmp_path / "bundles", "good", set_header("x-added", "1"))
    gw = start_gateway(with_plugin(make_config(port, [backend("echo", echo().address)]), "bundles", "good"))
    assert get(gw).status_code == 200
    assert httpx.get(f"{gw.url}/plain", headers=HOST).status_code == 200
    assert entries(gw, path="/api/orders")[-1]["plugin"] == "applied"
    assert entries(gw, path="/plain")[-1]["plugin"] is None  # no plugin bound
    text = gw.metrics()
    assert "gatewayd_plugin_failures_total{" not in text
    assert sample(text, "gatewayd_plugin_queue_depth") == 0


def test_failing_plugins_are_counted_by_route_and_code(start_gateway, echo, port, tmp_path):
    write_bundle(tmp_path / "bundles", "bad", "return { before_upstream = function() error('boom') end }")
    gw = start_gateway(with_plugin(make_config(port, [backend("echo", echo().address)]), "bundles", "bad"))
    assert get(gw).status_code == 500
    assert entries(gw, status=500, error="plugin_failed")[-1]["plugin"] == "failed"
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_plugin_failures_total{route="api",code="plugin_failed"}') == 1)
    assert sample(text, 'gatewayd_plugin_failures_total{route="api",code="plugin_failed"}') == 1
    assert sample(text, "gatewayd_plugin_queue_depth") == 0


def test_plugin_queue_depth_rises_with_queued_calls(start_gateway, echo, port, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    write_bundle(tmp_path / "bundles", "slow", SLOW)
    executor = {"threads": 1, "queue_capacity": 64, "queue_timeout_ms": 1000}
    gw = start_gateway(
        with_plugin(make_config(port, [backend("echo", echo().address)]), "bundles", "slow", executor=executor)
    )
    # One worker holds each call for its whole 10 ms budget, so a burst of
    # concurrent calls leaves a backlog for several hundred ms.
    with ThreadPoolExecutor(48) as pool:
        futures = [pool.submit(get, gw) for _ in range(48)]
        depth = 0.0
        deadline = time.monotonic() + 10
        while depth < 2 and time.monotonic() < deadline:
            depth = max(depth, sample(gw.metrics(), "gatewayd_plugin_queue_depth") or 0)
            time.sleep(0.01)
        for f in futures:
            f.result()
    assert depth >= 2, "queued Lua calls never showed in the gauge"
    scrape_until(gw, lambda t: sample(t, "gatewayd_plugin_queue_depth") == 0)
    assert sample(gw.metrics(), "gatewayd_plugin_queue_depth") == 0


def test_plugin_queue_depth_gauge_exists_without_plugins(start_gateway, echo, port):
    gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
    assert sample(gw.metrics(), "gatewayd_plugin_queue_depth") == 0


def test_upstream_responses_count_status_class_per_backend(start_gateway, echo, port):
    gw = start_gateway(make_config(port, [backend("echo", echo().address)], limits={"max_body_bytes": 1024}))
    with httpx.Client(timeout=10) as c:
        for path in ("/api/a", "/api/b", "/api/status/301", "/api/status/404", "/api/status/503"):
            c.get(f"{gw.url}{path}", headers=HOST)
        c.get(f"{gw.url}/api/reset", headers=HOST)  # upstream resets the connection
        c.get(f"{gw.url}/nope", headers=HOST)  # no route: no backend, no series
        # A chunked body over max_body_bytes is refused after a backend was chosen.
        chunks = (b"y" * 512 for _ in range(8))
        assert c.post(f"{gw.url}/api/c", headers=HOST, content=chunks).status_code == 413
    # A client that gives up on a slow upstream is not a backend error.
    with pytest.raises(httpx.TimeoutException):
        httpx.get(f"{gw.url}/api/slow", headers=HOST, timeout=0.3)
    has_error = lambda t, err: any(
        l.startswith("gatewayd_requests_total{") and f'error="{err}"' in l for l in t.splitlines()
    )
    series = lambda cls: f'gatewayd_upstream_responses_total{{backend="echo",status_class="{cls}"}}'
    text = scrape_until(
        gw,
        lambda t: sample(t, series("error")) == 1
        and sample(t, series("5xx")) == 1
        and has_error(t, "client_closed")
        and has_error(t, "body_too_large"),
    )
    assert has_error(text, "client_closed") and has_error(text, "body_too_large")
    assert sample(text, series("2xx")) == 2
    assert sample(text, series("3xx")) == 1
    assert sample(text, series("4xx")) == 1
    assert sample(text, series("5xx")) == 1
    assert sample(text, series("error")) == 1  # the reset only: not the abort or the 413
    assert "backend=\"_none\"" not in text


def test_edge_metric_families_and_log_fields(start_gateway, echo, port):
    config = make_config(port, [backend("echo", echo().address)])
    config["spec"]["listeners"][0]["client_ip"] = {"trusted_proxies": ["127.0.0.1/32"]}
    config["spec"]["policies"] = [
        {"id": "block", "kind": "ip_access", "deny": ["198.51.100.0/24"]},
        {"id": "web", "kind": "cors", "allow_origins": ["https://app.example.com"], "allow_methods": ["GET"]},
    ]
    config["spec"]["routes"][0]["policy_ids"] = ["block", "web"]
    # A fallback client is refused by every ip_access policy (spec 8.4 item 9),
    # so the malformed-header request goes to a route that binds none.
    open_route = copy.deepcopy(config["spec"]["routes"][0])
    open_route.update(id="open", policy_ids=[])
    open_route["matches"][0]["path"]["value"] = "/open"
    config["spec"]["routes"].append(open_route)
    gw = start_gateway(config)
    origin = "https://app.example.com"
    with httpx.Client(timeout=10) as c:
        url = f"{gw.url}/api/m"
        assert c.get(url, headers={**HOST, "x-forwarded-for": "198.51.100.7"}).status_code == 403
        assert c.get(f"{gw.url}/open", headers={**HOST, "x-forwarded-for": "unknown"}).status_code == 200
        assert c.options(url, headers={**HOST, "origin": origin, "access-control-request-method": "GET"}).status_code == 204
        assert c.options(url, headers={**HOST, "origin": origin, "access-control-request-method": "HEAD"}).status_code == 403
        assert c.get(url, headers={**HOST, "origin": origin}).status_code == 200
        assert c.get(url, headers={**HOST, "origin": "https://evil.example"}).status_code == 200
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_cors_preflights_total{route="api",result="denied"}') == 1)
    assert sample(text, 'gatewayd_ip_denied_total{route="api"}') == 1
    assert sample(text, 'gatewayd_cors_preflights_total{route="api",result="allowed"}') == 1
    assert sample(text, 'gatewayd_cors_preflights_total{route="api",result="denied"}') == 1
    assert sample(text, 'gatewayd_client_ip_fallbacks_total{listener="http",reason="malformed"}') == 1
    assert sample(text, 'gatewayd_requests_total{route="api",status_class="4xx",error="cors_preflight_denied"}') == 1
    # IPs are never labels.
    assert "198.51.100.7" not in text and "127.0.0.1\"" not in text
    lines = gw.access_log(until=lambda e: len(e) >= 6)
    assert [l.get("cors") for l in lines] == [None, None, "preflight", "preflight_denied", "allowed", "origin_not_allowed"]
    assert lines[0]["policy"] == "ip_denied" and lines[0]["client_ip"] == "198.51.100.7"
    assert lines[1]["client_ip_fallback"] == "malformed" and lines[1]["client_ip"] == "127.0.0.1"
    assert all(l["peer_ip"] == "127.0.0.1" for l in lines)
