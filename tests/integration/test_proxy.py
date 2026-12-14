"""End-to-end behaviour of `gatewayd serve` (spec section 3.8)."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import threading
import time

import httpx
import pytest

from conftest import backend, make_config
from upstreams import free_port

HOST = {"host": "api.localhost"}


def client(**kwargs) -> httpx.Client:
    return httpx.Client(timeout=10, **kwargs)


def raw_exchange(port: int, request: bytes) -> bytes:
    """Sends bytes verbatim (no client-side URL normalisation) and reads to EOF."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(request)
        chunks = []
        while True:
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
    return b"".join(chunks)


def test_forwards_body_query_and_status(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    body = os.urandom(100_000)
    with client() as c:
        r = c.post(f"{gw.url}/api/items?a=1&b=two%20x", headers=HOST, content=body)
    assert r.status_code == 200
    seen = r.json()
    assert seen["method"] == "POST"
    assert seen["path"] == "/api/items?a=1&b=two%20x"
    assert seen["body_len"] == len(body)
    assert seen["body_sha256"] == hashlib.sha256(body).hexdigest()


def test_raw_path_and_query_reach_upstream_unmodified(start_gateway, echo, port):
    """Routing and the backend must see the same target: no percent-decoding
    and no dot-segment normalisation after routing."""
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    targets = [
        "/api/a%2Fb/%7euser/x%2e%2e/y.?q=%2e%2e%2F&r=a+b&s=%41",
        "/api/.hidden/..x/x..?q=/../",
        "/api//double//slash?",
        "/api/x?a=1&a=2&%7e=%7E",
    ]
    for target in targets:
        reply = raw_exchange(
            gw.port,
            f"GET {target} HTTP/1.1\r\nhost: api.localhost\r\nconnection: close\r\n\r\n".encode(),
        )
        head, _, body = reply.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 200"), (target, head)
        import json

        assert json.loads(body)["path"] == target, target


DOT_SEGMENT_TARGETS = [
    "/api/../admin",
    "/api/../api/./x",
    "/api/./x",
    "/api/%2e%2e/admin",
    "/api/%2E%2E/admin",
    "/api/.%2E/admin",
    "/api/%2e./admin",
    "/api/%2e/x",
    "/api/x/..",
    "/api/x/%2e%2E?q=1",
    "/api/..?q=1",
    "/api/..;/admin",
    "/api/..;jsessionid=x/admin",
    "/api/.;x/y",
    "/api/%2e%2e;x/admin",
    "/api/..%3b/admin",
    "/api/x/..;",
]


def test_dot_segments_are_rejected_with_400(start_gateway, echo, port):
    """A dot segment (literal or percent-encoded) could let routing and the
    backend disagree about the path, so the gateway refuses it."""
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    for target in DOT_SEGMENT_TARGETS:
        reply = raw_exchange(
            gw.port,
            f"GET {target} HTTP/1.1\r\nhost: api.localhost\r\nconnection: close\r\n\r\n".encode(),
        )
        head, _, body = reply.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 400"), (target, head)
        assert b"content-type: application/json" in head.lower(), (target, head)
        parsed = json.loads(body)
        assert parsed["code"] == "bad_request" and parsed["request_id"], (target, parsed)


def test_dot_segments_are_rejected_over_h2c(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], http2=True))
    for target in ("/api/../admin", "/api/%2e%2e/admin", "/api/.%2E/x"):
        status, body = h2c_get(gw.port, target)
        assert status == 400, target
        assert json.loads(body)["code"] == "bad_request"


def test_multi_value_headers_survive_both_directions(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers=[("host", "api.localhost"), ("x-multi", "a"), ("x-multi", "b")])
    sent = [v for k, v in r.json()["headers"] if k == "x-multi"]
    assert sent == ["a", "b"] or sent == ["a, b"]
    assert r.headers.get_list("x-multi-resp") == ["one", "two"]


def test_request_id_is_sent_upstream_and_returned(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers={**HOST, "x-request-id": "client-chosen"})
    upstream_ids = [v for k, v in r.json()["headers"] if k == "x-request-id"]
    assert upstream_ids == [r.headers["x-request-id"]]
    assert r.headers["x-request-id"] != "client-chosen"


def test_upstream_statuses_pass_through(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        for status in (404, 500):
            r = c.get(f"{gw.url}/api/status/{status}", headers=HOST)
            assert r.status_code == status
            assert r.json()["upstream"] == "echo-a"


def test_unmatched_request_gets_no_route_404(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        for path, host in (("/apix", "api.localhost"), ("/api", "other.localhost")):
            r = c.get(f"{gw.url}{path}", headers={"host": host})
            assert r.status_code == 404
            assert r.headers["content-type"] == "application/json"
            assert r.json() == {"code": "no_route", "request_id": r.headers["x-request-id"]}


def test_head_error_has_no_body(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        r = c.head(f"{gw.url}/nothing", headers=HOST)
    assert r.status_code == 404
    assert r.content == b""


def test_refused_upstream_is_502(start_gateway, port):
    gw = start_gateway(make_config(port, [backend("dead", f"127.0.0.1:{free_port()}")]))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_unavailable"


def test_reset_upstream_is_502_and_not_retried(start_gateway, reset_server, port):
    gw = start_gateway(make_config(port, [backend("reset", reset_server.address)]))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] in {"upstream_unavailable", "upstream_invalid"}
    assert reset_server.accepted == 1


def test_slow_upstream_is_504(start_gateway, echo, port):
    up = echo()
    config = make_config(port, [backend("echo", up.address)], timeouts={"upstream_header_ms": 300})
    gw = start_gateway(config)
    with client() as c:
        r = c.get(f"{gw.url}/api/slow", headers=HOST)
    assert r.status_code == 504
    assert r.json()["code"] == "upstream_timeout"


def test_round_robin_across_two_endpoints(start_gateway, echo, port):
    a, b = echo("echo-a"), echo("echo-b")
    gw = start_gateway(make_config(port, [backend("pool", a.address, b.address)]))
    with client() as c:
        seen = [c.get(f"{gw.url}/api", headers=HOST).json()["upstream"] for _ in range(4)]
    assert seen in (["echo-a", "echo-b"] * 2, ["echo-b", "echo-a"] * 2)


def test_route_weights_split_between_backends(start_gateway, echo, port):
    a, b = echo("echo-a"), echo("echo-b")
    config = make_config(
        port,
        [backend("a", a.address), backend("b", b.address)],
        route_backends=[("a", 3), ("b", 1)],
    )
    gw = start_gateway(config)
    with client() as c:
        seen = [c.get(f"{gw.url}/api", headers=HOST).json()["upstream"] for _ in range(8)]
    assert seen.count("echo-a") == 6
    assert seen.count("echo-b") == 2


def test_upstream_connections_are_reused(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        ports = {c.get(f"{gw.url}/api", headers=HOST).json()["client_port"] for _ in range(5)}
    assert len(ports) == 1


def test_declared_body_over_limit_is_413(start_gateway, echo, port):
    up = echo(quiet=True)
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_body_bytes": 1024}))
    with client() as c:
        r = c.post(f"{gw.url}/api", headers=HOST, content=b"x" * 2048)
    assert r.status_code == 413
    assert r.json()["code"] == "body_too_large"


def test_streamed_body_over_limit_is_413(start_gateway, echo, port):
    up = echo(quiet=True)
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_body_bytes": 1024}))

    def chunks():
        for _ in range(8):
            yield b"y" * 512

    with client() as c:
        r = c.post(f"{gw.url}/api", headers=HOST, content=chunks())
    assert r.status_code == 413


def test_oversized_headers_are_431(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_header_bytes": 1024}))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers={**HOST, "x-big": "z" * 2000})
    assert r.status_code == 431
    assert r.json()["code"] == "header_too_large"


def test_max_in_flight_sheds_with_503(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_in_flight": 1}))
    results: list[int] = []

    def slow_call():
        with client() as c:
            results.append(c.get(f"{gw.url}/api/slow", headers=HOST).status_code)

    t = threading.Thread(target=slow_call)
    t.start()
    time.sleep(0.4)
    with client() as c:
        r = c.get(f"{gw.url}/api", headers=HOST)
    t.join()
    assert r.status_code == 503
    assert r.json()["code"] == "overloaded"
    assert results == [200]


def test_in_flight_capacity_is_released_after_failures(start_gateway, echo, port):
    """With max_in_flight=1 a leaked permit would turn every later request into 503."""
    up = echo(quiet=True)
    config = make_config(
        port,
        [backend("echo", up.address)],
        limits={"max_in_flight": 1, "max_body_bytes": 1024},
        timeouts={"upstream_header_ms": 500},
    )
    gw = start_gateway(config)

    def assert_capacity_free() -> None:
        # The permit is dropped as the request context is torn down, which can
        # trail the client-visible response by a moment; a leak never recovers.
        deadline = time.monotonic() + 5
        while True:
            with client() as c:
                status = c.get(f"{gw.url}/api", headers=HOST).status_code
            if status == 200 or time.monotonic() > deadline:
                assert status == 200
                return
            time.sleep(0.05)

    assert_capacity_free()
    with client() as c:
        assert c.get(f"{gw.url}/api/reset", headers=HOST).status_code == 502
    assert_capacity_free()
    with client() as c:
        assert c.get(f"{gw.url}/api/slow", headers=HOST).status_code == 504
    assert_capacity_free()
    with client() as c:
        assert c.post(f"{gw.url}/api", headers=HOST, content=b"x" * 2048).status_code == 413
    assert_capacity_free()
    # Client disconnects while the request body is still being sent.
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as s:
        s.sendall(b"POST /api HTTP/1.1\r\nhost: api.localhost\r\ncontent-length: 100\r\n\r\n0123456789")
        time.sleep(0.2)
    assert_capacity_free()
    # Client disconnects while the upstream is still working on the request.
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as s:
        s.sendall(b"GET /api/slow HTTP/1.1\r\nhost: api.localhost\r\n\r\n")
        time.sleep(0.2)
    assert_capacity_free()


def test_h2c_downstream(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], http2=True))
    with client(http1=False, http2=True) as c:
        r = c.get(f"{gw.url}/api/h2", headers=HOST)
    assert r.http_version == "HTTP/2"
    assert r.status_code == 200
    assert r.json()["path"] == "/api/h2"
    with client() as c:  # HTTP/1.1 still works on an h2c listener
        assert c.get(f"{gw.url}/api", headers=HOST).status_code == 200


def test_h2c_upstream(start_gateway, h2c_server, port):
    gw = start_gateway(make_config(port, [backend("h2", h2c_server.address, protocol="HTTP2")]))
    with client() as c:
        r = c.get(f"{gw.url}/api/over-h2", headers=HOST)
    assert r.status_code == 200
    assert r.json() == {"upstream": "h2-a", "protocol": "h2", "path": "/api/over-h2"}


def test_h2c_upstream_receives_raw_path_and_query(start_gateway, h2c_server, port):
    gw = start_gateway(make_config(port, [backend("h2", h2c_server.address, protocol="HTTP2")]))
    target = "/api/a%2Fb/%7e/x%2e%2e?q=%2F&r=a+b"
    reply = raw_exchange(
        gw.port,
        f"GET {target} HTTP/1.1\r\nhost: api.localhost\r\nconnection: close\r\n\r\n".encode(),
    )
    head, _, body = reply.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200"), head
    import json

    assert json.loads(body)["path"] == target


def test_access_log_is_json_without_query_or_credentials(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        c.get(f"{gw.url}/api/x?token=s3cr3t", headers={**HOST, "authorization": "Bearer s3cr3t"})
        c.get(f"{gw.url}/missing", headers=HOST)
    raw = gw.log_path.read_text()
    assert "s3cr3t" not in raw
    entries = gw.access_log(until=lambda lines: len(lines) >= 2)
    ok, missing = entries[-2], entries[-1]
    assert ok["path"] == "/api/x" and ok["status"] == 200 and ok["route_id"] == "api"
    assert ok["backend_id"] == "echo" and ok["error"] is None
    assert missing["status"] == 404 and missing["error"] == "no_route" and missing["route_id"] is None


def h2c_get(port: int, target: str, authority: str = "api.localhost") -> tuple[int, bytes]:
    """Prior-knowledge h2c GET with the :path sent verbatim."""
    import h2.config
    import h2.connection
    import h2.events

    conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=True, header_encoding="utf-8"))
    conn.initiate_connection()
    conn.send_headers(
        1,
        [(":method", "GET"), (":scheme", "http"), (":authority", authority), (":path", target)],
        end_stream=True,
    )
    status, body = 0, b""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall(conn.data_to_send())
        while True:
            data = s.recv(65536)
            if not data:
                break
            for event in conn.receive_data(data):
                if isinstance(event, h2.events.ResponseReceived):
                    status = int(dict(event.headers)[":status"])
                elif isinstance(event, h2.events.DataReceived):
                    body += event.data
                    conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                elif isinstance(event, h2.events.StreamEnded):
                    return status, body
            s.sendall(conn.data_to_send())
    return status, body


def test_h2c_downstream_raw_path_reaches_upstream_unmodified(start_gateway, echo, port):
    import json

    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], http2=True))
    target = "/api/a%2Fb/%7e/x%2e%2e?q=%2F&r=a+b"
    status, body = h2c_get(gw.port, target)
    assert status == 200
    assert json.loads(body)["path"] == target


def test_listener_in_use_exits_3_with_clear_error(tmp_path, echo, port):
    import json
    import subprocess

    from conftest import gatewayd_bin

    up = echo()
    config_path = tmp_path / "gateway.json"
    config_path.write_text(json.dumps(make_config(port, [backend("echo", up.address)])))
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", port))
        busy.listen()
        done = subprocess.run(
            [str(gatewayd_bin()), "serve", "--config", str(config_path)],
            capture_output=True,
            timeout=20,
        )
    assert done.returncode == 3
    stderr = done.stderr.decode()
    assert "LISTENER_UNAVAILABLE" in stderr and "/spec/listeners/0/address" in stderr
    assert "panicked" not in stderr


def test_serve_logs_ready_once_listeners_accept_connections(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    deadline = time.monotonic() + 10
    while True:
        lines = [json.loads(l) for l in gw.log_path.read_text().splitlines() if l.startswith("{")]
        events = [l.get("event") for l in lines]
        if "ready" in events or time.monotonic() > deadline:
            break
        time.sleep(0.05)
    assert events.count("ready") == 1, events
    assert events.index("starting") < events.index("ready"), events
    assert "runtime_panic" not in events


def test_client_forwarding_headers_are_replaced_not_trusted(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    spoofed = [
        ("host", "api.localhost"),
        ("x-forwarded-for", "6.6.6.6"),
        ("x-forwarded-for", "7.7.7.7"),
        ("forwarded", "for=6.6.6.6;proto=https"),
        ("x-forwarded-host", "evil.example"),
        ("x-forwarded-proto", "https"),
        ("x-real-ip", "6.6.6.6"),
    ]
    with client() as c:
        r = c.get(f"{gw.url}/api/xff", headers=spoofed)
    seen = r.json()["headers"]
    assert [v for k, v in seen if k == "x-forwarded-for"] == ["127.0.0.1"]
    for name in ("forwarded", "x-forwarded-host", "x-forwarded-proto", "x-real-ip"):
        assert [v for k, v in seen if k == name] == [], name


def test_sigquit_does_not_hand_listeners_to_the_upgrade_socket(start_gateway, echo, port):
    """Pingora maps SIGQUIT to a graceful upgrade that sends the listening
    fds to /tmp/pingora_upgrade.sock. The gateway must never do that."""
    upgrade_sock = "/tmp/pingora_upgrade.sock"
    if os.path.exists(upgrade_sock):
        pytest.skip(f"{upgrade_sock} already exists on this machine")
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    server = socket.socket(socket.AF_UNIX)
    server.bind(upgrade_sock)
    server.listen()
    server.settimeout(3)
    try:
        gw.proc.send_signal(signal.SIGQUIT)
        try:
            conn, _ = server.accept()
        except TimeoutError:
            pass
        else:
            conn.close()
            pytest.fail("gatewayd tried to hand its listening sockets to the upgrade socket")
        # Graceful terminate: still serving during the grace period.
        assert gw.proc.poll() is None
    finally:
        # The grace period cannot be interrupted; do not wait it out.
        gw.proc.kill()
        gw.proc.wait()
        server.close()
        os.unlink(upgrade_sock)
