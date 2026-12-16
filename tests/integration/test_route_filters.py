"""Route `filters`: URL rewrite, query, request and response header modifiers
(E1b, spec sections 5 and 7, FR-29). The echo upstream reports the raw
request target and every header it received, and answers with a few headers
of its own (`x-upstream`, two `x-multi-resp` lines, `server`)."""

from __future__ import annotations

import copy
import socket
import threading
import time

import httpx

from conftest import STREAM_TIMEOUTS, backend, make_config
from test_client_ip import log_line, send, upstream_values
from test_cors import APP, WEB
from test_ip_access import reload_to
from test_policy import jwks, jwt_policy, signing_key, trust, wait_for  # noqa: F401

REWRITE_FIELDS = ("original_path", "effective_path", "effective_host", "original_path_truncated", "effective_path_truncated")


def prefix_rewrite(value: str, **extra) -> dict:
    return {"type": "url_rewrite", "path": {"type": "replace_prefix_match", "value": value}, **extra}


def filters_config(port: int, upstream: str, filters: list[dict], **kwargs) -> dict:
    """`make_config`'s `api` route (PathPrefix /api on api.localhost) with `filters`."""
    config = make_config(port, [backend("echo", upstream)], **kwargs)
    config["spec"]["routes"][0]["filters"] = filters
    return config


def test_prefix_and_full_path_rewrite(start_gateway, echo, port):
    up = echo().address
    gw = start_gateway(filters_config(port, up, [prefix_rewrite("/internal", hostname="Orders.Internal")]))
    r = send(gw, "/api/orders/7?x=1&x=2")
    assert r.status_code == 200
    # The query is untouched; the Host is the rewritten, lowercased hostname.
    assert r.json()["path"] == "/internal/orders/7?x=1&x=2"
    assert upstream_values(r, "host") == ["orders.internal"]
    line = log_line(gw, "/api/orders/7")
    assert line["path"] == "/api/orders/7"
    assert (line["original_path"], line["effective_path"]) == ("/api/orders/7", "/internal/orders/7")
    assert line["effective_host"] == "orders.internal"
    assert "original_path_truncated" not in line and "path_truncated" not in line

    # The bare prefix and a trailing slash.
    assert send(gw, "/api").json()["path"] == "/internal"
    assert send(gw, "/api/").json()["path"] == "/internal/"

    # A prefix that is not at a segment boundary does not match the route.
    assert send(gw, "/apix/1").status_code == 404

    # replace_full_path, and no hostname: the Host stays as received and no
    # effective_host is logged.
    full = [{"type": "url_rewrite", "path": {"type": "replace_full_path", "value": "/health"}}]
    reload_to(gw, filters_config(port, up, full), 2)
    r = send(gw, "/api/anything/at/all?y=1")
    assert r.json()["path"] == "/health?y=1"
    assert upstream_values(r, "host") == ["api.localhost"]
    line = log_line(gw, "/api/anything/at/all")
    assert (line["original_path"], line["effective_path"]) == ("/api/anything/at/all", "/health")
    assert "effective_host" not in line

    # A host-only rewrite keeps the path but still logs both paths.
    reload_to(gw, filters_config(port, up, [{"type": "url_rewrite", "hostname": "svc.internal"}]), 3)
    r = send(gw, "/api/keep?z=1")
    assert r.json()["path"] == "/api/keep?z=1"
    assert upstream_values(r, "host") == ["svc.internal"]
    line = log_line(gw, "/api/keep")
    assert (line["original_path"], line["effective_path"], line["effective_host"]) == ("/api/keep", "/api/keep", "svc.internal")


def test_host_rewrite_reaches_http2_upstreams(start_gateway, h2c_server, port):
    config = make_config(port, [backend("h2", h2c_server.address, protocol="HTTP2")])
    config["spec"]["routes"][0]["filters"] = [prefix_rewrite("/internal", hostname="orders.internal")]
    gw = start_gateway(config)
    r = send(gw, "/api/orders/7?x=1")
    assert r.status_code == 200
    # `:authority` is built from the rewritten Host, and the path is rewritten.
    assert r.headers["x-upstream-authority"] == "orders.internal"
    assert r.json()["path"] == "/internal/orders/7?x=1"


class RawUpstream:
    """A one-connection-at-a-time HTTP/1.1 upstream that records the request
    line byte for byte. The echo upstream is Python's `http.server`, which
    collapses a leading `//` in the target, so it cannot show what the gateway
    wrote."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.address = f"127.0.0.1:{self.sock.getsockname()[1]}"
        self.request_lines: list[str] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                self.request_lines.append(data.split(b"\r\n", 1)[0].decode("latin-1"))
                conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nok")

    def close(self) -> None:
        self.sock.close()


def test_an_effective_path_may_start_with_two_slashes(start_gateway, h2c_server, port):
    """`replace_prefix_match` with `/` keeps the rest as received, so `/api//a`
    becomes `//a`: a valid request target that neither the `http` URI types nor
    Pingora's HTTP/1.1 and HTTP/2 upstream writers may refuse (spec 5.6)."""
    raw = RawUpstream()
    try:
        root = prefix_rewrite("/")
        gw = start_gateway(filters_config(port, raw.address, [root]))
        for target in ("/api//a?x=1", "/api//", "/api/a//b"):
            assert send(gw, target).status_code == 200
        assert raw.request_lines == ["GET //a?x=1 HTTP/1.1", "GET // HTTP/1.1", "GET /a//b HTTP/1.1"]
        line = log_line(gw, "/api//a")
        assert (line["original_path"], line["effective_path"]) == ("/api//a", "//a")

        config = make_config(port, [backend("h2", h2c_server.address, protocol="HTTP2")])
        config["spec"]["routes"][0]["filters"] = [root]
        reload_to(gw, config, 2)
        r = send(gw, "/api//a?x=1")
        assert r.status_code == 200
        assert r.json()["path"] == "//a?x=1"
    finally:
        raw.close()


def test_the_query_never_reaches_the_access_log(start_gateway, echo, port):
    filters = [
        prefix_rewrite("/internal", hostname="orders.internal"),
        {"type": "request_query_modifier", "set": [{"name": "token", "value": "setsecret"}]},
    ]
    gw = start_gateway(filters_config(port, echo().address, filters))
    r = send(gw, "/api/orders/7?x=secret&y=%73ecret")
    assert r.json()["path"] == "/internal/orders/7?x=secret&y=%73ecret&token=setsecret"
    line = log_line(gw, "/api/orders/7")
    assert (line["original_path"], line["effective_path"]) == ("/api/orders/7", "/internal/orders/7")
    text = gw.log_path.read_text()
    for needle in ("x=secret", "secret", "token", "?", "%73ecret"):
        assert needle not in "\n".join(l for l in text.splitlines() if "/internal/orders/7" in l), needle


def test_encoded_path_bytes_are_kept_and_never_decoded(start_gateway, echo, port):
    gw = start_gateway(filters_config(port, echo().address, [prefix_rewrite("/in%2Fternal")]))
    r = send(gw, "/api/a%2Fb%3Fc%25/%7Euser;p=1?q=%2F")
    assert r.json()["path"] == "/in%2Fternal/a%2Fb%3Fc%25/%7Euser;p=1?q=%2F"
    # The rewrite never decodes: the matched prefix is raw too.
    assert send(gw, "/ap%69/x").status_code == 404
    line = log_line(gw, "/api/a%2Fb%3Fc%25/%7Euser;p=1")
    assert line["effective_path"] == "/in%2Fternal/a%2Fb%3Fc%25/%7Euser;p=1"


def test_query_modifier(start_gateway, echo, port):
    modifier = {
        "type": "request_query_modifier",
        "set": [{"name": "format", "value": "json"}],
        "add": [{"name": "trace", "value": "1"}],
        "remove": ["debug"],
    }
    up = echo().address
    gw = start_gateway(filters_config(port, up, [modifier]))
    assert send(gw, "/api/q?debug=1&keep=2&format=xml&debug=3").json()["path"] == "/api/q?keep=2&format=json&trace=1"
    assert send(gw, "/api/q").json()["path"] == "/api/q?format=json&trace=1"
    # An empty result drops the question mark.
    reload_to(gw, filters_config(port, up, [{"type": "request_query_modifier", "remove": ["debug"]}]), 2)
    assert send(gw, "/api/q?debug=1&debug=2").json()["path"] == "/api/q"
    # A query modifier alone is not a url_rewrite: no rewrite log fields.
    line = log_line(gw, "/api/q")
    assert not [name for name in REWRITE_FIELDS if name in line]


def test_duplicate_query_and_header_values_are_deterministic(start_gateway, echo, port):
    filters = [
        {"type": "request_query_modifier", "set": [{"name": "a", "value": "9"}], "remove": ["b"]},
        {
            "type": "request_header_modifier",
            "set": [{"name": "x-dup", "value": "only"}],
            "add": [{"name": "x-many", "value": "three"}],
            "remove": ["x-gone"],
        },
    ]
    gw = start_gateway(filters_config(port, echo().address, filters))
    r = send(gw, "/api/d?a=1&b=2&a=3&b=4&c=5", [
        ("x-dup", "1"), ("x-dup", "2"), ("x-many", "one"), ("x-many", "two"), ("x-gone", "1"), ("x-gone", "2"),
    ])
    assert r.json()["path"] == "/api/d?a=9&c=5"
    assert upstream_values(r, "x-dup") == ["only"]
    assert upstream_values(r, "x-many") == ["one", "two", "three"]
    assert upstream_values(r, "x-gone") == []


def test_request_header_modifier(start_gateway, echo, port):
    filters = [{
        "type": "request_header_modifier",
        "set": [{"name": "x-api-version", "value": "1"}],
        "add": [{"name": "x-tag", "value": "b"}],
        "remove": ["x-debug"],
    }]
    gw = start_gateway(filters_config(port, echo().address, filters))
    r = send(gw, "/api/h", [("x-api-version", "0"), ("x-tag", "a"), ("x-debug", "1"), ("x-other", "kept")])
    assert upstream_values(r, "x-api-version") == ["1"]
    assert upstream_values(r, "x-tag") == ["a", "b"]
    assert upstream_values(r, "x-debug") == []
    assert upstream_values(r, "x-other") == ["kept"]
    # The gateway's own headers come after the modifier and are not touched by it.
    assert upstream_values(r, "x-request-id") == [r.headers["x-request-id"]]
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    # No rewrite log fields without a url_rewrite.
    line = log_line(gw, "/api/h")
    assert not [name for name in REWRITE_FIELDS if name in line]


def test_protected_and_framing_headers_reach_upstream_unchanged(start_gateway, echo, port):
    filters = [
        {"type": "request_header_modifier", "set": [{"name": "x-api-version", "value": "1"}], "remove": ["x-debug"]},
        prefix_rewrite("/internal"),
    ]
    gw = start_gateway(filters_config(port, echo().address, filters))
    body = b"0123456789" * 10
    with httpx.Client(timeout=10) as c:
        r = c.post(
            f"{gw.url}/api/p?x=1",
            headers=[
                ("host", "api.localhost"), ("authorization", "Bearer abc"), ("cookie", "sid=1"),
                ("x-forwarded-for", "6.6.6.6"), ("x-request-id", "client-chosen"), ("x-debug", "1"),
            ],
            content=body,
        )
    assert r.status_code == 200
    seen = r.json()
    assert (seen["method"], seen["path"], seen["body_len"]) == ("POST", "/internal/p?x=1", len(body))
    assert upstream_values(r, "content-length") == [str(len(body))]
    assert upstream_values(r, "host") == ["api.localhost"]
    assert upstream_values(r, "authorization") == ["Bearer abc"]
    assert upstream_values(r, "cookie") == ["sid=1"]
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    assert upstream_values(r, "x-request-id") == [r.headers["x-request-id"]]
    assert r.headers["x-request-id"] != "client-chosen"
    assert upstream_values(r, "x-debug") == []


def test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth(start_gateway, echo, port, jwks, trust, signing_key):
    up = echo().address
    config = make_config(port, [backend("echo", up)])
    config["spec"]["policies"] = [jwt_policy(jwks.url)]
    secure = copy.deepcopy(config["spec"]["routes"][0])
    secure.update(id="secure", policy_ids=["jwt"], filters=[prefix_rewrite("/public")])
    secure["matches"][0]["path"]["value"] = "/secure"
    public = copy.deepcopy(config["spec"]["routes"][0])
    public.update(id="public", policy_ids=[])
    public["matches"][0]["path"]["value"] = "/public"
    config["spec"]["routes"] = [secure, public]
    gw = start_gateway(config, env=trust)

    # The rewrite lands on a public prefix, but the request is authorised by
    # the route that matched (/secure), not by the route its effective path
    # would select.
    assert send(gw, "/public/open").status_code == 200
    wait_for(lambda: send(gw, "/secure/orders", [("authorization", f"Bearer {signing_key.token('alice')}")]).status_code == 200)
    refused = send(gw, "/secure/orders/7")
    assert refused.status_code == 401
    assert refused.json()["code"] == "unauthorized"
    assert "x-upstream" not in refused.headers
    token = signing_key.token("alice")
    r = send(gw, "/secure/orders/7?x=1", [("authorization", f"Bearer {token}")])
    assert r.status_code == 200
    assert r.json()["path"] == "/public/orders/7?x=1"
    assert upstream_values(r, "authorization") == [f"Bearer {token}"]
    lines = gw.access_log(until=lambda es: {200, 401} <= {e["status"] for e in es if e["path"] == "/secure/orders/7"})
    by_status = {e["status"]: e for e in lines if e["path"] == "/secure/orders/7"}
    accepted, denied = by_status[200], by_status[401]
    expected = [("route_id", "secure"), ("jwt_policy", "jwt"), ("path", "/secure/orders/7"),
                ("original_path", "/secure/orders/7"), ("effective_path", "/public/orders/7")]
    assert [(k, accepted[k]) for k, _ in expected] == expected
    # The rejected request logs the original path, the route and the 401; both
    # paths are logged because the route has a url_rewrite.
    assert (denied["route_id"], denied["policy"], denied["jwt_policy"]) == ("secure", "auth_rejected", None)
    assert (denied["original_path"], denied["effective_path"]) == ("/secure/orders/7", "/public/orders/7")


def test_routes_without_filters_are_unchanged(start_gateway, echo, port):
    config = make_config(port, [backend("echo", echo().address)])
    config["spec"]["routes"][0]["filters"] = []  # an empty list is accepted and does nothing
    gw = start_gateway(config)
    r = send(gw, "/api/plain/%2F?x=1&x=2", [("x-a", "1"), ("x-a", "2")])
    assert r.json()["path"] == "/api/plain/%2F?x=1&x=2"
    assert upstream_values(r, "x-a") == ["1", "2"]
    assert upstream_values(r, "host") == ["api.localhost"]
    line = log_line(gw, "/api/plain/%2F")
    assert not [name for name in REWRITE_FIELDS if name in line]


def test_response_header_modifier(start_gateway, echo, port):
    filters = [{
        "type": "response_header_modifier",
        "set": [{"name": "x-upstream", "value": "edge"}, {"name": "cache-control", "value": "private"}],
        "add": [{"name": "x-multi-resp", "value": "three"}],
        "remove": ["server"],
    }]
    config = filters_config(port, echo().address, filters, limits={"max_body_bytes": 1024})
    gw = start_gateway(config)
    r = send(gw, "/api/r")
    assert r.status_code == 200 and r.json()["path"] == "/api/r"
    assert r.headers.get_list("x-upstream") == ["edge"]
    assert r.headers.get_list("x-multi-resp") == ["one", "two", "three"]
    assert r.headers.get_list("cache-control") == ["private"]
    assert "server" not in r.headers
    assert r.headers["content-type"] == "application/json"
    # The gateway's own answers are not the upstream's: no response modifier applies.
    with httpx.Client(timeout=10) as c:
        refused = c.post(f"{gw.url}/api/big", headers={"host": "api.localhost"}, content=b"x" * 2048)
    assert refused.status_code == 413
    assert refused.headers["cache-control"] == "no-store"
    assert "x-multi-resp" not in refused.headers
    assert send(gw, "/nowhere").status_code == 404
    # No rewrite log fields: a response modifier is not a url_rewrite.
    assert not [name for name in REWRITE_FIELDS if name in log_line(gw, "/api/r")]


def test_response_modifier_applies_to_head_responses(start_gateway, echo, port):
    filters = [{"type": "response_header_modifier", "set": [{"name": "x-upstream", "value": "edge"}], "remove": ["server"]}]
    gw = start_gateway(filters_config(port, echo().address, filters))
    with httpx.Client(timeout=10) as c:
        r = c.head(f"{gw.url}/api/h", headers={"host": "api.localhost"})
    assert r.status_code == 200 and r.content == b""
    assert r.headers.get_list("x-upstream") == ["edge"] and "server" not in r.headers


def test_response_modifier_and_cors_share_vary(start_gateway, echo, port):
    config = filters_config(port, echo().address, [{
        "type": "response_header_modifier",
        "add": [{"name": "vary", "value": "accept"}],
        "set": [{"name": "x-edge", "value": "1"}],
    }])
    config["spec"]["policies"] = [WEB]
    config["spec"]["routes"][0]["policy_ids"] = ["web"]
    gw = start_gateway(config)
    r = send(gw, "/api/v", [("origin", APP)])
    assert r.status_code == 200
    # The modifier ran first; the CORS step then merged `Origin` into its line.
    assert r.headers.get_list("vary") == ["accept, Origin"]
    assert r.headers["access-control-allow-origin"] == APP
    assert r.headers["x-edge"] == "1"


def test_response_modifier_keeps_sse_and_chunked_streaming(start_gateway, echo, port):
    filters = [{"type": "response_header_modifier", "set": [{"name": "x-edge", "value": "yes"}], "remove": ["cache-control"]}]
    gw = start_gateway(filters_config(port, echo().address, filters, timeouts=STREAM_TIMEOUTS))
    received = b""
    first_at = None
    started = time.monotonic()
    with httpx.Client(timeout=10) as c, c.stream(
        "GET", f"{gw.url}/api/events", headers={"host": "api.localhost", "accept": "text/event-stream"}
    ) as r:
        assert r.status_code == 200
        assert r.headers["x-edge"] == "yes" and "cache-control" not in r.headers
        assert r.headers["transfer-encoding"] == "chunked"
        for chunk in r.iter_raw():
            received += chunk
            if first_at is None and b"data: one" in received:
                first_at = time.monotonic() - started
    # The first event reaches the client before the upstream's first 1.2 s pause ends.
    assert first_at is not None and first_at < 1.0, first_at
    assert received == b"data: one\n\ndata: two\n\ndata: three\n\n"

    # A plain GET keeps the short read timeout (`upstream_header_ms`, 500 ms), so
    # the gap stays well below it; the property is that chunks arrive one by one.
    gap = 0.25
    drip = []
    started = time.monotonic()
    with httpx.Client(timeout=10) as c, c.stream(
        "GET", f"{gw.url}/api/drip?chunks=3&gap_ms=250", headers={"host": "api.localhost"}
    ) as r:
        assert r.headers["x-edge"] == "yes"
        for chunk in r.iter_raw():
            drip.append((time.monotonic() - started, chunk))
    assert b"".join(c for _, c in drip) == b"chunk-0\nchunk-1\nchunk-2\n"
    # Lower bounds only (load lag cannot break them): three separate reads, spread
    # over the upstream's pauses, so nothing was buffered or coalesced.
    assert len(drip) >= 3, drip
    assert drip[-1][0] - drip[0][0] >= 0.8 * 2 * gap, drip
