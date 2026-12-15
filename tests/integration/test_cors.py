"""Policy `cors`: preflights answered by the gateway, CORS headers on actual
responses and gateway errors, `Vary` (E1a, spec sections 3.4 and 11.1, FR-28)."""

from __future__ import annotations

import socket

import h2.config
import h2.connection
import h2.events
import httpx

from conftest import backend, make_config
from test_client_ip import log_line, sample, scrape_until
from test_policy import jwks, jwt_policy, limit_policy, signing_key, trust, wait_for  # noqa: F401
from upstreams import free_port

APP = "https://app.example.com"
WEB = {
    "id": "web",
    "kind": "cors",
    "allow_origins": [APP, "http://localhost:5173"],
    "allow_methods": ["GET", "POST", "PUT"],
    "allow_headers": ["authorization", "content-type", "x-api-version"],
    "expose_headers": ["x-request-id"],
    "allow_credentials": True,
    "max_age_seconds": 600,
}
PREFLIGHT_VARY = "Origin, Access-Control-Request-Method, Access-Control-Request-Headers"
METHODS = ["GET", "HEAD", "POST", "PUT"]


def route(route_id: str, prefix: str, backend_id: str, policy_ids: list[str], methods: list[str] | None = None) -> dict:
    return {
        "id": route_id,
        "listener_id": "http",
        "hostnames": ["api.localhost"],
        "matches": [{"path": {"type": "PathPrefix", "value": prefix}, "methods": methods or METHODS}],
        "action": {"type": "forward", "backend_refs": [{"backend_id": backend_id, "weight": 1}]},
        "policy_ids": policy_ids,
        "plugin_ids": [],
    }


def cors_config(port: int, upstream: str, *, policies: list[dict] | None = None,
                routes: list[dict] | None = None, backends: list[dict] | None = None, **kwargs) -> dict:
    """One `cors` route `api` on /api (policy WEB), unless `routes` replaces it."""
    config = make_config(port, [backend("echo", upstream), *(backends or [])], **kwargs)
    config["spec"]["policies"] = policies or [WEB]
    config["spec"]["routes"] = routes or [route("api", "/api", "echo", ["web"])]
    return config


def request(gw, method: str, path: str, headers: list[tuple[str, str]] | None = None, **kwargs) -> httpx.Response:
    with httpx.Client(timeout=10) as c:
        return c.request(method, f"{gw.url}{path}", headers=[("host", "api.localhost"), *(headers or [])], **kwargs)


def preflight(gw, path: str, origin: str = APP, method: str = "PUT", request_headers: str | None = None) -> httpx.Response:
    headers = [("origin", origin), ("access-control-request-method", method)]
    if request_headers is not None:
        headers.append(("access-control-request-headers", request_headers))
    return request(gw, "OPTIONS", path, headers)


def cors_headers(r: httpx.Response) -> dict[str, str]:
    return {k: v for k, v in r.headers.items() if k.startswith("access-control-")}


def assert_actual_cors(r: httpx.Response, origin: str = APP) -> None:
    """The headers of an actual response to an allowed origin."""
    assert cors_headers(r) == {
        "access-control-allow-origin": origin,
        "access-control-allow-credentials": "true",
        "access-control-expose-headers": "x-request-id",
    }, dict(r.headers)
    assert r.headers.get_list("vary") == ["Origin"]


def test_preflight_allowed_is_204_and_never_forwarded(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address))
    r = preflight(gw, "/api/pre", request_headers="Content-Type, X-API-Version,,")
    assert r.status_code == 204
    assert r.content == b""
    assert "content-length" not in r.headers
    assert cors_headers(r) == {
        "access-control-allow-origin": APP,
        "access-control-allow-methods": "GET, POST, PUT",
        "access-control-allow-headers": "authorization, content-type, x-api-version",
        "access-control-allow-credentials": "true",
        "access-control-max-age": "600",
    }
    assert r.headers["vary"] == PREFLIGHT_VARY
    assert r.headers["x-request-id"]
    # Origins are compared normalised; the configured origin is answered.
    assert preflight(gw, "/api/pre", origin="HTTPS://App.Example.com:443", method="GET").headers[
        "access-control-allow-origin"] == APP
    line = log_line(gw, "/api/pre")
    assert (line["status"], line["route_id"], line["cors"]) == (204, "api", "preflight")
    # Never forwarded: no backend chosen, no upstream answer.
    assert line["backend_id"] is None and line["upstream"] is None and line["upstream_status"] is None
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_cors_preflights_total{route="api",result="allowed"}') == 2)
    assert sample(text, 'gatewayd_cors_preflights_total{route="api",result="allowed"}') == 2
    assert 'gatewayd_upstream_responses_total{backend="echo"' not in text


def test_preflight_denied_origin_method_header_is_403_without_cors_headers(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address))
    denied = [
        preflight(gw, "/api/d1", origin="https://evil.example"),
        preflight(gw, "/api/d2", origin="null"),
        preflight(gw, "/api/d3", method="HEAD"),  # a route method the policy does not allow
        preflight(gw, "/api/d4", request_headers="content-type, x-other"),
    ]
    for r in denied:
        assert r.status_code == 403
        assert r.json() == {"code": "cors_preflight_denied", "request_id": r.headers["x-request-id"]}
        assert cors_headers(r) == {}
        assert r.headers["vary"] == PREFLIGHT_VARY
        assert r.headers["cache-control"] == "no-store"
    for path in ("/api/d1", "/api/d2", "/api/d3", "/api/d4"):
        line = log_line(gw, path)
        assert (line["status"], line["error"], line["cors"]) == (403, "cors_preflight_denied", "preflight_denied")
        assert line["backend_id"] is None
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_cors_preflights_total{route="api",result="denied"}') == 4)
    assert sample(text, 'gatewayd_cors_preflights_total{route="api",result="denied"}') == 4


def test_credentialed_cors_echoes_the_configured_origin(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address))
    r = request(gw, "GET", "/api/c1", [("origin", "http://LOCALHOST:5173")])
    assert r.status_code == 200
    assert_actual_cors(r, origin="http://localhost:5173")
    assert log_line(gw, "/api/c1")["cors"] == "allowed"
    # A disallowed origin still reaches the upstream, without CORS headers.
    r = request(gw, "GET", "/api/c2", [("origin", "https://evil.example")])
    assert r.status_code == 200 and r.json()["path"] == "/api/c2"
    assert cors_headers(r) == {}
    assert r.headers.get_list("vary") == ["Origin"]
    assert log_line(gw, "/api/c2")["cors"] == "origin_not_allowed"
    # Two Origin values match nothing.
    r = request(gw, "GET", "/api/c3", [("origin", APP), ("origin", APP)])
    assert cors_headers(r) == {}


def test_vary_origin_on_every_response_including_no_origin_and_errors(start_gateway, echo, port):
    config = cors_config(port, echo().address, limits={"max_body_bytes": 1024})
    config["spec"]["routes"].append(route("plain", "/plain", "echo", []))
    gw = start_gateway(config)
    no_origin = request(gw, "GET", "/api/v1")
    assert no_origin.status_code == 200
    assert no_origin.headers.get_list("vary") == ["Origin"]
    assert cors_headers(no_origin) == {}
    assert "cors" not in log_line(gw, "/api/v1")
    error = request(gw, "POST", "/api/v2", [("origin", APP)], content=b"x" * 2048)
    assert error.status_code == 413
    assert_actual_cors(error)
    # No route, so no policy: no CORS header and no Vary.
    unrouted = request(gw, "GET", "/nope", [("origin", APP)])
    assert unrouted.status_code == 404
    assert cors_headers(unrouted) == {} and "vary" not in unrouted.headers
    # A route without cors is untouched.
    plain = request(gw, "GET", "/plain/x", [("origin", APP)])
    assert plain.status_code == 200
    assert cors_headers(plain) == {} and "vary" not in plain.headers


def test_expose_headers_and_max_age(start_gateway, echo, port):
    up = echo().address
    gw = start_gateway(cors_config(port, up))
    r = request(gw, "GET", "/api/e", [("origin", APP)])
    assert r.headers["access-control-expose-headers"] == "x-request-id"
    assert preflight(gw, "/api/e").headers["access-control-max-age"] == "600"
    # Without expose_headers and max_age_seconds neither header is sent.
    bare = {**WEB}
    del bare["expose_headers"], bare["max_age_seconds"], bare["allow_headers"]
    gw.write_config(cors_config(port, up, policies=[bare]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    r = request(gw, "GET", "/api/e", [("origin", APP)])
    assert "access-control-expose-headers" not in r.headers
    p = preflight(gw, "/api/e")
    assert p.status_code == 204
    assert "access-control-max-age" not in p.headers
    assert "access-control-allow-headers" not in p.headers


def test_gateway_errors_carry_cors_headers(start_gateway, echo, port, jwks, trust, signing_key):
    refused = f"127.0.0.1:{free_port()}"
    sick = backend("sick", f"127.0.0.1:{free_port()}")
    sick["health"] = {"active": {"interval_ms": 1000, "timeout_ms": 500, "unhealthy_threshold": 1}}
    policies = [
        WEB,
        jwt_policy(jwks.url),
        {"id": "block", "kind": "ip_access", "deny": ["127.0.0.0/8"]},
        limit_policy("one", "client_ip", 1, 1),
    ]
    routes = [
        route("auth", "/auth", "echo", ["jwt", "web"]),
        route("deny", "/deny", "echo", ["block", "web"]),
        route("limit", "/limit", "echo", ["one", "web"]),
        route("down", "/down", "refused", ["web"]),
        route("sick", "/sick", "sick", ["web"]),
    ]
    config = cors_config(port, echo().address, policies=policies, routes=routes,
                         backends=[backend("refused", refused), sick], limits={"max_body_bytes": 1024})
    gw = start_gateway(config, env=trust)
    origin = [("origin", APP)]
    token = signing_key.token("alice")
    wait_for(lambda: request(gw, "GET", "/auth/x", [("authorization", f"Bearer {token}")]).status_code == 200)
    sick_answer = wait_for(lambda: (r := request(gw, "GET", "/sick/x", origin)).status_code == 503 and r)

    limit_statuses = [request(gw, "GET", "/limit/x", origin) for _ in range(5)]
    answers = {
        (401, "unauthorized"): request(gw, "GET", "/auth/x", origin),
        (403, "ip_denied"): request(gw, "GET", "/deny/x", origin),
        (413, "body_too_large"): request(gw, "POST", "/auth/x", origin, content=b"x" * 2048),
        (429, "rate_limited"): next(r for r in limit_statuses if r.status_code == 429),
        (502, "upstream_unavailable"): request(gw, "GET", "/down/x", origin),
        (503, "no_healthy_upstream"): sick_answer,
    }
    for (status, code), r in answers.items():
        assert (r.status_code, r.json()["code"]) == (status, code)
        assert_actual_cors(r)
        assert r.headers["cache-control"] == "no-store"
    # A preflight refused by ip_access carries no Access-Control-* header:
    # only the allowed 204 does.
    refused = preflight(gw, "/deny/x", method="GET")
    assert (refused.status_code, refused.json()["code"]) == (403, "ip_denied")
    assert cors_headers(refused) == {}
    assert refused.headers["vary"] == PREFLIGHT_VARY


def test_preflight_does_not_authorise_the_actual_request(start_gateway, echo, port, jwks, trust, signing_key):
    policies = [WEB, jwt_policy(jwks.url), limit_policy("pair", "jwt_subject", 1, 2)]
    routes = [route("api", "/api", "echo", ["jwt", "pair", "web"])]
    gw = start_gateway(cors_config(port, echo().address, policies=policies, routes=routes), env=trust)
    warm = signing_key.token("warmup")
    wait_for(lambda: request(gw, "GET", "/api/w", [("authorization", f"Bearer {warm}")]).status_code == 200)

    for _ in range(20):
        r = preflight(gw, "/api/p", method="GET", request_headers="authorization")
        assert r.status_code == 204
    # The preflight granted nothing: no token is still 401, with CORS headers.
    r = request(gw, "GET", "/api/p", [("origin", APP)])
    assert r.status_code == 401
    assert_actual_cors(r)
    # And it spent no rate-limit token: alice's burst of 2 is intact.
    alice = [("origin", APP), ("authorization", f"Bearer {signing_key.token('alice')}")]
    assert [request(gw, "GET", "/api/p", alice).status_code for _ in range(2)] == [200, 200]


def _read_head(sock: socket.socket, buffer: bytes) -> tuple[bytes, bytes]:
    """Reads one response head; returns (head, the bytes after it)."""
    while b"\r\n\r\n" not in buffer:
        data = sock.recv(65536)
        assert data, f"connection closed after {buffer!r}"
        buffer += data
    head, _, rest = buffer.partition(b"\r\n\r\n")
    return head, rest


def test_a_preflight_keeps_an_http1_connection_alive_unless_it_declared_a_body(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address))
    options = (b"OPTIONS /api/k HTTP/1.1\r\nhost: api.localhost\r\norigin: https://app.example.com\r\n"
               b"access-control-request-method: GET\r\n")
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as s:
        s.sendall(options + b"\r\n")
        head, rest = _read_head(s, b"")
        assert head.startswith(b"HTTP/1.1 204"), head
        s.sendall(b"GET /api/k HTTP/1.1\r\nhost: api.localhost\r\n\r\n")
        head, rest = _read_head(s, rest)
        assert head.startswith(b"HTTP/1.1 200"), head
    # With a declared body the gateway answers and closes the connection.
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as s:
        s.sendall(options + b"content-length: 5\r\n\r\nhello")
        head, rest = _read_head(s, b"")
        assert head.startswith(b"HTTP/1.1 204"), head
        while (data := s.recv(65536)):
            rest += data
        assert rest == b""


def test_a_preflight_over_h2c_is_answered_and_the_connection_stays_usable(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address, http2=True))
    conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=True, header_encoding="utf-8"))
    conn.initiate_connection()
    base = [(":scheme", "http"), (":authority", "api.localhost"), (":path", "/api/h2")]
    answers: dict[int, dict] = {}
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as s:
        s.sendall(conn.data_to_send())
        for stream_id, headers in (
            (1, [(":method", "OPTIONS"), *base, ("origin", APP), ("access-control-request-method", "PUT")]),
            (3, [(":method", "GET"), *base, ("origin", APP)]),
        ):
            conn.send_headers(stream_id, headers, end_stream=True)
            s.sendall(conn.data_to_send())
            while stream_id not in answers or not answers[stream_id].get("ended"):
                data = s.recv(65536)
                assert data, "connection closed"
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        answers.setdefault(event.stream_id, {})["headers"] = dict(event.headers)
                    elif isinstance(event, h2.events.DataReceived):
                        conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        answers.setdefault(event.stream_id, {})["ended"] = True
                s.sendall(conn.data_to_send())
    pre, actual = answers[1]["headers"], answers[3]["headers"]
    assert pre[":status"] == "204"
    assert pre["access-control-allow-origin"] == APP and pre["vary"] == PREFLIGHT_VARY
    assert actual[":status"] == "200"
    assert actual["access-control-allow-origin"] == APP


def test_options_without_a_cors_preflight_route_is_forwarded_as_before(start_gateway, echo, port):
    routes = [
        route("plain", "/plain", "echo", [], methods=["GET", "OPTIONS"]),
        route("api", "/api", "echo", ["web"], methods=["GET", "OPTIONS"]),
    ]
    gw = start_gateway(cors_config(port, echo().address, routes=routes))
    # A route without cors: the upstream answers its own preflights.
    r = preflight(gw, "/plain/x", method="GET")
    assert r.status_code == 200 and r.json()["method"] == "OPTIONS"
    assert cors_headers(r) == {}
    # A cors route whose matches do not include the requested method: no
    # preflight route, so the OPTIONS request is an ordinary one, forwarded,
    # and gets the actual-response CORS headers.
    r = preflight(gw, "/api/x", method="PUT")
    assert r.status_code == 200 and r.json()["method"] == "OPTIONS"
    assert_actual_cors(r)
    # OPTIONS without Access-Control-Request-Method is not a preflight either.
    r = request(gw, "OPTIONS", "/api/y", [("origin", APP)])
    assert r.status_code == 200 and r.json()["method"] == "OPTIONS"
