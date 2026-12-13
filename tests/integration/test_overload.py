"""Resource protection and the best-effort total deadline (V7)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time

import httpx
import pytest

from conftest import backend, gatewayd_bin, make_config
from test_policy import jwks, jwt_policy, policy_config, signing_key, trust  # noqa: F401

HOST = {"host": "api.localhost"}


def wait_until(check, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, message
        time.sleep(0.1)


def sample(text: str, series: str) -> float | None:
    """Value of one exact series line (`name{labels}`) in a scrape."""
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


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


def test_max_in_flight_rejects_and_counts(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_in_flight": 1}))
    slow = threading.Thread(target=lambda: httpx.get(f"{gw.url}/api/slow", headers=HOST, timeout=10))
    slow.start()
    try:
        wait_until(lambda: sample(gw.metrics(), "gatewayd_in_flight") == 1, 5, "slow request not in flight")
        r = httpx.get(f"{gw.url}/api/x", headers=HOST, timeout=10)
    finally:
        slow.join()
    assert r.status_code == 503
    assert r.json()["code"] == "overloaded"
    wait_until(
        lambda: sample(gw.metrics(), "gatewayd_overload_rejections_total") == 1, 10, "rejection not counted"
    )


def test_a_client_that_stops_reading_releases_its_slot(start_gateway, echo, port):
    """Pingora has no downstream write timeout by default; without one this
    client would hold the only in-flight slot forever."""
    up = echo()
    config = make_config(
        port,
        [backend("echo", up.address)],
        limits={"max_in_flight": 1},
        timeouts={"idle_ms": 1000},
    )
    gw = start_gateway(config)
    stalled = socket.socket()
    try:
        stalled.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        stalled.connect(("127.0.0.1", gw.port))
        stalled.sendall(b"GET /api/big?bytes=67108864 HTTP/1.1\r\nhost: api.localhost\r\n\r\n")
        wait_until(lambda: sample(gw.metrics(), "gatewayd_in_flight") == 1, 10, "big download not in flight")
        # Never read: the gateway's writes stall, then the 1 s write timeout ends it.
        wait_until(
            lambda: httpx.get(f"{gw.url}/api/x", headers=HOST, timeout=10).status_code == 200,
            30,
            "the stalled client kept its in-flight slot",
        )
    finally:
        stalled.close()


def test_an_unread_stderr_pipe_drops_log_lines_but_keeps_serving(tmp_path, echo, port):
    up = echo()
    config = make_config(port, [backend("echo", up.address)])
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    proc = subprocess.Popen(
        [str(gatewayd_bin()), "serve", "--config", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    # Reading stderr below blocks until the gateway prints "ready"; this guard
    # ends a gateway that never does.
    guard = threading.Timer(60, proc.kill)
    guard.start()
    try:
        metrics_url = None
        for raw in proc.stderr:  # read only until ready, then never again
            line = json.loads(raw) if raw.startswith(b"{") else {}
            if line.get("event") == "starting":
                metrics_url = f"http://{line['metrics_address']}/metrics"
            if line.get("event") == "ready":
                break
        guard.cancel()
        assert metrics_url, "the gateway never became ready"
        with httpx.Client(timeout=10) as c:
            # Far more access-log bytes than a pipe buffer and the log queue hold.
            for i in range(6000):
                assert c.get(f"http://127.0.0.1:{port}/api/{i}", headers=HOST).status_code == 200
            wait_until(
                lambda: (sample(c.get(metrics_url).text, "gatewayd_access_log_dropped_total") or 0) > 0,
                20,
                "no dropped log line was counted",
            )
            wait_until(
                lambda: sample(c.get(metrics_url).text, "gatewayd_in_flight") == 0, 10, "requests still in flight"
            )
            # Logging trouble must not change readiness: still alive, still serving.
            assert proc.poll() is None
            assert c.get(f"http://127.0.0.1:{port}/api/after", headers=HOST).status_code == 200
    finally:
        guard.cancel()
        proc.kill()
        proc.wait()
        proc.stderr.close()


def test_an_unread_stderr_pipe_keeps_jwks_fresh(tmp_path, echo, port, jwks, trust, signing_key):
    """Event lines go through the bounded log queue, so a stderr nobody reads
    cannot stall the JWKS refresher (which would end in fail-closed 503s)."""
    config = policy_config(port, echo().address, [jwt_policy(jwks.url, refresh_seconds=1, max_stale_seconds=4)], ["jwt"])
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    proc = subprocess.Popen(
        [str(gatewayd_bin()), "serve", "--config", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env={**os.environ, **trust},
    )
    guard = threading.Timer(120, proc.kill)
    guard.start()
    try:
        metrics_url = None
        for raw in proc.stderr:  # read only until ready, then never again
            line = json.loads(raw) if raw.startswith(b"{") else {}
            if line.get("event") == "starting":
                metrics_url = f"http://{line['metrics_address']}/metrics"
            if line.get("event") == "ready":
                break
        assert metrics_url, "the gateway never became ready"
        auth = {**HOST, "authorization": f"Bearer {signing_key.token('alice')}"}
        base = f"http://127.0.0.1:{port}"
        with httpx.Client(timeout=10) as c:
            wait_until(lambda: c.get(f"{base}/api/x", headers=auth).status_code == 200, 20, "the token was never accepted")
            # Far more log bytes than the pipe and the queue hold.
            for i in range(6000):
                c.get(f"{base}/nope/{i}", headers=HOST)
            for _ in range(8):
                time.sleep(1)
                age = sample(c.get(metrics_url).text, 'gatewayd_jwks_age_seconds{policy="jwt"}')
                assert age is not None and age < 4, f"the JWKS went stale: {age}"
                assert c.get(f"{base}/api/x", headers=auth).status_code == 200
    finally:
        guard.cancel()
        proc.kill()
        proc.wait()
        proc.stderr.close()


def test_running_out_of_file_descriptors_is_survived(tmp_path, echo, port):
    if os.name != "posix":
        pytest.skip("needs a POSIX shell and ulimit")
    import resource  # POSIX only

    limit = 96  # gatewayd's own descriptors take part of it
    attempts = limit + 64  # more connections than the gateway can accept
    client_soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if client_soft != resource.RLIM_INFINITY and client_soft < attempts + 64:
        pytest.skip(f"the test process itself may only hold {client_soft} descriptors")
    up = echo()
    config = make_config(port, [backend("echo", up.address)])
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    stderr_path = tmp_path / "gatewayd.stderr"
    log = open(stderr_path, "wb")
    # `ulimit` runs in the child's shell only; the test process keeps its limit.
    proc = subprocess.Popen(
        ["/bin/sh", "-c", 'ulimit -n "$0" && exec "$@"', str(limit), str(gatewayd_bin()), "serve", "--config", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=log,
    )
    idle: list[socket.socket] = []
    try:
        wait_until(lambda: b'"event":"ready"' in stderr_path.read_bytes(), 40, "not ready")
        for _ in range(attempts):
            s = socket.socket()
            s.settimeout(5)
            try:
                s.connect(("127.0.0.1", port))
            except OSError:
                s.close()
                break
            idle.append(s)
        assert len(idle) > limit, "could not open enough connections to exhaust the gateway"
        # The gateway is out of descriptors, so it cannot serve a new client
        # (this proves the test really created the pressure).
        assert not _ok(f"http://127.0.0.1:{port}/api/x", timeout=2)
        for s in idle:
            s.close()
        idle.clear()
        # Pingora sleeps 1 s after EMFILE; once descriptors are free it serves.
        wait_until(
            lambda: _ok(f"http://127.0.0.1:{port}/api/x"), 30, "the gateway did not recover after EMFILE"
        )
        assert proc.poll() is None
    finally:
        for s in idle:
            s.close()
        proc.kill()
        proc.wait()
        log.close()


def _ok(url: str, timeout: float = 3) -> bool:
    try:
        return httpx.get(url, headers=HOST, timeout=timeout).status_code == 200
    except httpx.HTTPError:
        return False
