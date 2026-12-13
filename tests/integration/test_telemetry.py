"""Metrics endpoint, access-log fields, log levels and redaction (V7)."""

from __future__ import annotations

import copy
import json
import re
import socket
import subprocess
import time

import httpx

from conftest import backend, gatewayd_bin, make_config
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
