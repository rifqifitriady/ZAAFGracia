"""Admin socket: endpoints, file safety, reload rejections, SIGHUP (spec section 3.1)."""

from __future__ import annotations

import json
import os
import signal
import socket
import stat
import subprocess
import threading
import time

import httpx

from conftest import admin_request, admin_socket_path, backend, gatewayd_bin, make_config
from test_policy import (  # noqa: F401  (fixtures: jwks, signing_key, trust)
    get, jwks, jwt_policy, policy_config, signing_key, trust,
)
from upstreams import free_port

HOST = {"host": "api.localhost"}


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def test_health_status_and_socket_mode(start_gateway, echo, port):
    gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
    assert stat.S_IMODE(os.stat(gw.admin_socket).st_mode) == 0o660
    assert gw.admin("GET", "/health/live") == (200, {"live": True})
    assert gw.admin("GET", "/health/ready") == (200, {"ready": True})
    status, body = gw.admin("GET", "/v1/status")
    assert status == 200
    assert body["generation"] == 1 and body["ready"] is True and body["shutting_down"] is False
    assert len(body["config_sha256"]) == 64
    assert body["retained_generations"] == [] and body["last_reload"] is None
    assert {"reload", "metrics", "log_level", "total_deadline"} <= set(body["capabilities"])
    assert {"client_ip", "ip_access", "cors", "route_filters"} <= set(body["capabilities"])
    assert gw.admin("GET", "/nope")[0] == 404
    status, problem = gw.admin("GET", "/v1/reload")
    assert status == 405 and problem["code"] == "method_not_allowed"


def test_reload_applies_rejects_and_keeps_the_generation(start_gateway, echo, port):
    a, b = echo("echo-a"), echo("echo-b")
    config = make_config(port, [backend("echo", a.address)])
    gw = start_gateway(config)
    assert httpx.get(f"{gw.url}/api/x", headers=HOST).headers["x-upstream"] == "echo-a"

    gw.write_config(make_config(port, [backend("echo", b.address)]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2 and body["previous"] == 1 and body["changed"] is True
    assert httpx.get(f"{gw.url}/api/x", headers=HOST).headers["x-upstream"] == "echo-b"

    gw.config_path.write_text("{ not json")
    status, problem = gw.admin("POST", "/v1/reload")
    assert status == 422 and problem["code"] == "CONFIG_INVALID" and problem["errors"]

    # The new address is only compared against the active one: the reload is
    # rejected before anything binds it.
    moved = make_config(free_port(), [backend("echo", b.address)])
    gw.write_config(moved)
    status, problem = gw.admin("POST", "/v1/reload")
    assert status == 409 and problem["code"] == "RESTART_REQUIRED"
    assert problem["errors"][0]["pointer"] == "/spec/listeners/0/address"

    status, body = gw.admin("GET", "/v1/status")
    assert body["generation"] == 2 and body["last_reload"]["result"] == "restart_required"
    assert httpx.get(f"{gw.url}/api/x", headers=HOST).headers["x-upstream"] == "echo-b"


def test_concurrent_admin_reload_is_409(start_gateway, echo, port):
    # A JWKS server that accepts TCP but never answers keeps the reload in its
    # 5 s JWKS prefetch, long enough for a second reload to collide.
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(16)
    held: list[socket.socket] = []
    try:
        gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
        slow = make_config(port, [backend("echo", echo().address)])
        slow["spec"]["policies"] = [{
            "id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": "https://issuer.test",
            "audience": "api", "jwks_url": f"https://localhost:{silent.getsockname()[1]}/jwks.json",
            "refresh_seconds": 300, "max_stale_seconds": 900, "clock_skew_seconds": 5,
        }]
        slow["spec"]["routes"][0]["policy_ids"] = ["jwt"]
        gw.write_config(slow)
        results = {}
        first = threading.Thread(target=lambda: results.setdefault("first", gw.admin("POST", "/v1/reload")))
        first.start()
        # The gateway connecting to the silent JWKS server proves the first
        # reload is inside its prefetch, whatever the machine's speed.
        silent.settimeout(30)
        held.append(silent.accept()[0])
        status, problem = gw.admin("POST", "/v1/reload")
        first.join(timeout=40)
        assert status == 409 and problem["code"] == "reload_in_progress"
        assert results["first"][0] == 200
        # Published anyway; the JWT route fails closed (401 without a token or
        # 503 jwks_unavailable, depending on the order of the checks), never 200.
        assert httpx.get(f"{gw.url}/api/x", headers=HOST).status_code in (401, 503)
    finally:
        for conn in held:
            conn.close()
        silent.close()


def test_malformed_oversized_slow_and_pipelined_requests(start_gateway, echo, port):
    gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
    status, problem = gw.admin("POST", "/v1/reload", raw=b"POST /v1/reload HTTP/1.1\r\ncontent-length: 4\r\n\r\nabcd")
    assert status == 400 and problem["code"] == "body_not_allowed"
    status, problem = gw.admin("GET", "/", raw=b"GET /v1/status HTTP/1.1\r\nx-pad: " + b"a" * 9000 + b"\r\n\r\n")
    assert status == 431
    # A slow client is cut after the 5 s read timeout; others are still served.
    slow = socket.socket(socket.AF_UNIX)
    slow.connect(gw.admin_socket)
    slow.sendall(b"GET /v1/sta")
    assert gw.admin("GET", "/health/live")[0] == 200
    slow.settimeout(30)
    started = time.monotonic()
    assert slow.recv(1) == b""
    assert time.monotonic() - started < 25
    slow.close()
    # Pipelining: only the first request is answered.
    status, body = gw.admin("GET", "/", raw=b"GET /health/live HTTP/1.1\r\n\r\nGET /v1/status HTTP/1.1\r\n\r\n")
    assert status == 200 and body == {"live": True}


def test_stale_socket_is_reused_and_a_live_one_is_refused(start_gateway, echo, port, tmp_path):
    path = admin_socket_path()
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(path)
    stale.close()  # leaves a socket file nobody listens on
    config = make_config(port, [backend("echo", echo().address)])
    config["spec"]["admin"]["socket_path"] = path
    gw = start_gateway(config)
    assert gw.admin("GET", "/health/live")[0] == 200
    # A second gateway on the same admin socket must refuse to start. It fails
    # at the admin bind, before Pingora binds its listener.
    second = make_config(free_port(), [backend("echo", echo().address)])
    second["spec"]["admin"]["socket_path"] = path
    config_file = tmp_path / "second.json"
    config_file.write_text(json.dumps(second))
    out = subprocess.run([str(gatewayd_bin()), "serve", "--config", str(config_file), "--output", "json"],
                         capture_output=True, timeout=60)
    assert out.returncode == 3
    assert b"ADMIN_UNAVAILABLE" in out.stdout
    assert gw.admin("GET", "/health/live")[0] == 200


def test_sighup_reloads_and_coalesces(start_gateway, echo, port):
    a, b = echo("echo-a"), echo("echo-b")
    gw = start_gateway(make_config(port, [backend("echo", a.address)]))
    gw.write_config(make_config(port, [backend("echo", b.address)]))
    gw.proc.send_signal(signal.SIGHUP)
    wait_for(lambda: gw.admin("GET", "/v1/status")[1]["generation"] == 2)
    assert httpx.get(f"{gw.url}/api/x", headers=HOST).headers["x-upstream"] == "echo-b"
    for _ in range(5):
        gw.proc.send_signal(signal.SIGHUP)
    wait_for(lambda: gw.admin("GET", "/v1/status")[1]["last_reload"]["trigger"] == "sighup")
    time.sleep(1)
    assert gw.proc.poll() is None, "SIGHUP must not end the process"
    generation = gw.admin("GET", "/v1/status")[1]["generation"]
    assert 3 <= generation <= 7


def test_sighup_reload_with_a_jwt_policy_keeps_the_signal_thread_alive(
        start_gateway, echo, port, jwks, trust, signing_key):
    """A SIGHUP reload registers its JWKS caches on the signal thread, inside a
    tokio runtime. A blocking registration would panic there, kill the thread
    and silently stop every later SIGHUP reload."""
    a, b, c = echo("echo-a"), echo("echo-b"), echo("echo-c")
    gw = start_gateway(policy_config(port, a.address, [jwt_policy(jwks.url)], ["jwt"]), env=trust)
    token = signing_key.token("alice")
    wait_for(lambda: get(gw, token).status_code == 200)

    # First SIGHUP: the JWT policy is carried over unchanged.
    gw.write_config(policy_config(port, b.address, [jwt_policy(jwks.url)], ["jwt"]))
    gw.proc.send_signal(signal.SIGHUP)
    wait_for(lambda: gw.admin("GET", "/v1/status")[1]["generation"] == 2)
    r = get(gw, token)
    assert r.status_code == 200 and r.headers["x-upstream"] == "echo-b"

    # Second SIGHUP: a changed JWT policy builds a new cache that needs its own
    # refresh task. Applying it proves the signal thread survived the first.
    gw.write_config(policy_config(port, c.address, [jwt_policy(jwks.url, refresh_seconds=120)], ["jwt"]))
    gw.proc.send_signal(signal.SIGHUP)
    wait_for(lambda: gw.admin("GET", "/v1/status")[1]["generation"] == 3)
    r = wait_for(lambda: (resp := get(gw, token)).status_code == 200 and resp)
    assert r.headers["x-upstream"] == "echo-c"
    assert gw.admin("GET", "/v1/status")[1]["last_reload"]["trigger"] == "sighup"
    assert "panicked" not in gw.log_path.read_text()
    assert gw.proc.poll() is None
