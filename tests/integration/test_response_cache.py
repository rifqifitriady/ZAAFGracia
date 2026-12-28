"""The opt-in local response cache for public GET and HEAD responses.

Every test runs the real `gatewayd serve` against a scripted upstream that
counts what it receives (`cache_upstream.py`). A hit is recognised by the
upstream's request count, by the `Age` header and by the `cache` field of the
access log, never by the body alone."""

from __future__ import annotations

import copy
import gzip
import json
import socket
import subprocess
import threading
import time
import uuid

import h2.config
import h2.connection
import h2.events
import httpx
import pytest

from cache_upstream import CacheUpstream
from conftest import backend, gatewayd_bin, make_config
from test_cors import APP, WEB
from test_ip_access import reload_to
from test_policy import jwks, jwt_policy, signing_key, trust, wait_for  # noqa: F401  (fixtures)

HOST = {"host": "api.localhost"}
CANARY = f"canary-{uuid.uuid4().hex}"  # an obviously fake secret built per run, never a credential


@pytest.fixture
def up():
    server = CacheUpstream()
    yield server
    server.close()


def cache_config(port: int, upstream: str, policy: dict | None = None, store: dict | None = None, **kwargs) -> dict:
    """`make_config`'s `api` route (PathPrefix /api on api.localhost) bound to a `response_cache` policy."""
    config = make_config(port, [backend("origin", upstream)], **kwargs)
    config["spec"]["policies"] = [{"id": "cache", "kind": "response_cache", **(policy or {})}]
    config["spec"]["routes"][0]["policy_ids"] = ["cache"]
    config["spec"]["response_cache_store"] = store if store is not None else {}
    return config


def get(gw, path: str, headers: dict | None = None, method: str = "GET") -> httpx.Response:
    with httpx.Client(timeout=10) as client:
        return client.request(method, f"{gw.url}{path}", headers={**HOST, **(headers or {})})


def logged(gw, path: str, count: int = 1) -> list[dict]:
    """The access-log lines of `path`, once `count` of them were written."""
    entries = gw.access_log(until=lambda lines: sum(1 for e in lines if e["path"] == path.split("?")[0]) >= count)
    return [e for e in entries if e["path"] == path.split("?")[0]]


def status_cache(gw) -> dict | None:
    code, body = gw.admin("GET", "/v1/status")
    assert code == 200
    return body["cache"]


def flush(gw, body: dict | bytes | None = None) -> tuple[int, dict]:
    payload = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    raw = (
        b"POST /v1/cache/flush HTTP/1.1\r\nhost: gatewayd\r\nconnection: close\r\n"
        + f"content-length: {len(payload)}\r\n\r\n".encode()
        + payload
    )
    return gw.admin("POST", "/v1/cache/flush", raw=raw)


def metric(gw, series: str) -> float:
    for line in gw.metrics().splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


# ---- the core: hit, miss, HEAD, Vary, freshness --------------------------------------------------


def test_a_second_request_is_a_hit_and_the_upstream_sees_one(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    first = get(gw, "/api/item")
    second = get(gw, "/api/item")
    assert (first.status_code, second.status_code) == (200, 200)
    assert first.text == second.text == "/api/item#1"
    assert "age" not in first.headers and "age" in second.headers
    assert up.count("/api/item") == 1
    lines = logged(gw, "/api/item", 2)
    assert [e["cache"] for e in lines] == ["miss", "hit"]
    assert "cache_age_seconds" in lines[1]
    assert metric(gw, 'gatewayd_cache_requests_total{route="api",result="hit"}') == 1
    assert metric(gw, 'gatewayd_cache_requests_total{route="api",result="miss"}') == 1


def test_head_is_served_from_a_stored_get_and_never_fills_the_cache(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    # A HEAD first goes upstream as a HEAD and stores nothing a GET could use.
    assert get(gw, "/api/h", method="HEAD").status_code == 200
    assert up.count("/api/h", "HEAD") == 1
    assert get(gw, "/api/h").text == "/api/h#2"
    # Now a GET is stored: a HEAD is a hit and has no body.
    head = get(gw, "/api/h", method="HEAD")
    assert head.content == b"" and "age" in head.headers
    assert up.count("/api/h") == 2


def test_vary_keeps_one_entry_per_value_and_the_default_policy_ignores_nothing_else(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, {"vary": ["accept-language"]}))
    up.rule("/api/v", headers=[("Cache-Control", "max-age=60"), ("Vary", "Accept-Language")])
    en = get(gw, "/api/v", {"accept-language": "en"}).text
    de = get(gw, "/api/v", {"accept-language": "de"}).text
    assert en != de and up.count("/api/v") == 2
    assert get(gw, "/api/v", {"accept-language": "en"}).text == en
    assert get(gw, "/api/v", {"accept-language": "de"}).text == de
    assert up.count("/api/v") == 2
    # The same path without the header is a third entry, not a copy of either.
    assert get(gw, "/api/v").text not in (en, de)


def test_an_expired_entry_is_revalidated_and_a_304_refreshes_it(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/r", headers=[("Cache-Control", "max-age=3")], etag='"v1"')
    assert get(gw, "/api/r").text == "/api/r#1"
    time.sleep(3.4)
    again = get(gw, "/api/r")
    assert again.status_code == 200 and again.text == "/api/r#1"  # the stored body, after a 304
    assert up.count("/api/r") == 2
    assert dict(up.headers_of()).get("if-none-match") == ['"v1"']
    assert [e["cache"] for e in logged(gw, "/api/r", 2)] == ["miss", "revalidated"]
    # And it is fresh again.
    assert get(gw, "/api/r").text == "/api/r#1" and up.count("/api/r") == 2


# ---- what must never be shared -------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers, reason",
    [
        ({"authorization": f"Bearer {CANARY}"}, "authorization"),
        ({"cookie": f"sid={CANARY}"}, "cookie"),
        ({"x-api-key": CANARY}, "unknown_header"),
        ({"x-tenant-id": "tenant-a"}, "unknown_header"),
        ({"range": "bytes=0-1"}, "range"),
        ({"cache-control": "no-store"}, "request_no_store"),
        ({"x-http-method-override": "DELETE"}, "method_override"),
        ({"x-http-method": "DELETE"}, "method_override"),
        ({"x-method-override": "DELETE"}, "method_override"),
        ({"proxy-authorization": f"Basic {CANARY}"}, "authorization"),
        ({"x-original-url": "/admin"}, "unknown_header"),
        ({"x-rewrite-url": "/admin"}, "unknown_header"),
    ],
)
def test_requests_that_carry_identity_or_unkeyed_inputs_bypass_the_cache(start_gateway, up, port, headers, reason):
    gw = start_gateway(cache_config(port, up.address))
    path = "/api/leak"
    assert get(gw, path).text == "/api/leak#1"  # a public caller fills the entry
    r = get(gw, path, headers)
    assert r.text == "/api/leak#2" and "age" not in r.headers  # went upstream, not served from the entry
    assert logged(gw, path, 2)[-1]["cache"] == "bypass"
    assert logged(gw, path, 2)[-1]["cache_reason"] == reason
    # What the bypassed request carried is never stored: the next public caller still gets the public entry.
    assert get(gw, path).text == "/api/leak#1"
    # The other order, on a cold key: the request that carries the input comes first and must leave nothing
    # behind, so the public caller after it gets an answer of its own and only then a stored one.
    cold = "/api/leak-cold"
    entries = status_cache(gw)["entries"]
    first = get(gw, cold, headers)
    assert first.text == "/api/leak-cold#1" and "age" not in first.headers
    assert status_cache(gw)["entries"] == entries  # nothing was stored for the credentialed answer
    public = get(gw, cold)
    assert public.text == "/api/leak-cold#2" and "age" not in public.headers  # never the credentialed answer
    assert get(gw, cold).text == "/api/leak-cold#2" and up.count(cold) == 2  # the public answer is the stored one
    assert logged(gw, cold, 3)[0]["cache_reason"] == reason


def test_forwarding_headers_a_caller_spoofs_never_reach_the_upstream_of_a_cached_route(start_gateway, up, port):
    """The gateway removes these headers for every route, so on a cached route the upstream never sees them and
    they cannot shape the stored answer. It checks the gateway's header clean-up, not the cache's own rules
    (those are the bypass tests above)."""
    gw = start_gateway(cache_config(port, up.address))
    path = "/api/poison"
    spoofed = {"x-forwarded-host": "evil.example", "x-forwarded-proto": "https", "x-real-ip": "203.0.113.9",
               "forwarded": "for=203.0.113.9;host=evil.example"}
    get(gw, path, spoofed)
    sent = up.headers_of()
    assert not set(spoofed) & set(sent)  # the upstream never sees them, so they cannot shape the stored answer
    r = get(gw, path)
    assert "age" in r.headers and up.count(path) == 1


def test_a_credential_in_the_query_bypasses_the_cache(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    path = f"/api/q?access_token={CANARY}"
    get(gw, path)
    get(gw, path)
    assert up.count(path) == 2
    assert {e["cache_reason"] for e in logged(gw, "/api/q", 2)} == {"query_credential"}


def test_responses_that_are_not_public_are_not_stored(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    cases = {
        "/api/sc": [("Cache-Control", "max-age=60"), ("Set-Cookie", f"sid={CANARY}")],
        "/api/pr": [("Cache-Control", "private, max-age=60")],
        "/api/ns": [("Cache-Control", "no-store")],
        "/api/vs": [("Cache-Control", "max-age=60"), ("Vary", "*")],
        "/api/nt": [],
    }
    for path, headers in cases.items():
        up.rule(path, headers=headers)
        get(gw, path)
        get(gw, path)
        assert up.count(path) == 2, path
    up.rule("/api/err", status=500, headers=[("Cache-Control", "max-age=60")])
    get(gw, "/api/err")
    get(gw, "/api/err")
    assert up.count("/api/err") == 2
    assert (status_cache(gw) or {"entries": 0})["entries"] == 0


def test_the_caller_address_is_not_sent_upstream_on_a_cached_route_but_is_on_a_bypassed_request(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    get(gw, "/api/xff")
    assert "x-forwarded-for" not in up.headers_of()
    get(gw, "/api/xff2", {"authorization": "Bearer x"})
    assert "x-forwarded-for" in up.headers_of()


def test_two_different_hosts_do_not_share_an_entry(start_gateway, up, port):
    config = cache_config(port, up.address)
    config["spec"]["routes"][0]["hostnames"] = ["api.localhost", "other.localhost"]
    gw = start_gateway(config)
    a = get(gw, "/api/hosts", {"host": "api.localhost"}).text
    b = get(gw, "/api/hosts", {"host": "other.localhost"}).text
    assert a != b and up.count("/api/hosts") == 2


@pytest.mark.parametrize("name", ["X-Unkeyed", "Cookie", "Authorization", "Accept-Language"])
def test_a_vary_outside_the_keyed_set_is_not_stored(start_gateway, up, port, name):
    # The key holds only the headers the policy lists in `vary`; an answer that varies on anything else
    # cannot be told apart by it, so it is never stored.
    gw = start_gateway(cache_config(port, up.address))
    path = f"/api/vo-{name.lower()}"
    up.rule(path, headers=[("Cache-Control", "max-age=60"), ("Vary", name)])
    for _ in range(2):
        r = get(gw, path)
        assert r.status_code == 200 and "age" not in r.headers
    assert up.count(path) == 2
    # The first answer is judged and refused; the predictor then sends the second one upstream unjudged.
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="vary_unsupported"}') == 1
    assert [e["cache"] for e in logged(gw, path, 2)] == ["miss", "bypass"]
    assert (status_cache(gw) or {"entries": 0})["entries"] == 0


def test_a_set_cookie_added_by_the_response_header_modifier_is_never_stored_or_shared(start_gateway, up, port):
    config = cache_config(port, up.address)
    session = f"sid={CANARY}"
    config["spec"]["routes"][0]["filters"] = [{
        "type": "response_header_modifier",
        "add": [{"name": "set-cookie", "value": session}],
    }]
    gw = start_gateway(config)
    # The upstream's answer is public; the cookie exists only because the route adds it, after the upstream.
    up.rule("/api/modcookie", headers=[("Cache-Control", "max-age=60")])
    for _ in range(2):
        r = get(gw, "/api/modcookie")
        assert r.status_code == 200 and "age" not in r.headers
        assert r.headers.get_list("set-cookie") == [session]
    assert up.count("/api/modcookie") == 2  # nothing was stored, so no caller got another's cookie
    assert (status_cache(gw) or {"entries": 0})["entries"] == 0
    # The first answer is judged and refused; the predictor then sends the second one upstream unjudged.
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="set_cookie"}') == 1
    assert [e["cache"] for e in logged(gw, "/api/modcookie", 2)] == ["miss", "bypass"]


def test_a_client_that_refused_gzip_is_never_given_a_gzip_entry_stored_for_star(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/star", headers=[("Cache-Control", "max-age=60"), ("Content-Encoding", "gzip")], body=GZIPPED)
    # A client that accepts anything fills an entry, and the next one of its class is served from it.
    assert get(gw, "/api/star", {"accept-encoding": "*"}).status_code == 200
    assert "age" in get(gw, "/api/star", {"accept-encoding": "*"}).headers and up.count("/api/star") == 1
    # `gzip;q=0, *` accepts everything but gzip: it is another class, so the gzip entry is not served to it
    # and what it gets from the upstream is not stored under its key.
    refused = {"accept-encoding": "gzip;q=0, *"}
    for _ in range(2):
        r = get(gw, "/api/star", refused)
        assert r.status_code == 200 and "age" not in r.headers
    assert up.count("/api/star") == 3
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="encoding_not_accepted"}') >= 2


# ---- nothing secret is logged, measured or reported -----------------------------------------------


def test_no_request_secret_reaches_the_log_the_metrics_or_the_status(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    get(gw, f"/api/canary?access_token={CANARY}", {"authorization": f"Bearer {CANARY}", "cookie": f"sid={CANARY}"})
    get(gw, "/api/canary")
    get(gw, "/api/canary")
    logged(gw, "/api/canary", 3)
    code, status = gw.admin("GET", "/v1/status")
    assert code == 200
    everything = gw.log_path.read_text() + gw.metrics() + json.dumps(status)
    assert CANARY not in everything


# ---- coalescing, limits, cancellation -------------------------------------------------------------


def test_concurrent_misses_share_one_upstream_request(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/slow", headers=[("Cache-Control", "max-age=60")], delay=0.5)
    results: list[str] = []
    lock = threading.Lock()

    def one() -> None:
        text = get(gw, "/api/slow").text
        with lock:
            results.append(text)

    threads = [threading.Thread(target=one) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 20 and set(results) == {"/api/slow#1"}
    assert up.count("/api/slow") == 1
    lines = [e["cache"] for e in logged(gw, "/api/slow", 20)]
    assert lines.count("miss") == 1 and set(lines) == {"miss", "hit"}  # one filled, the others were served by it
    assert metric(gw, "gatewayd_cache_fill_bytes") == 0


def test_a_chunked_body_over_the_limit_is_not_stored_and_releases_everything(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, {"max_body_bytes": 4096}))
    up.rule("/api/big", headers=[("Cache-Control", "max-age=60")], chunked=True, total_bytes=64 * 1024, chunk_bytes=1024)
    first = get(gw, "/api/big")
    assert len(first.content) == 64 * 1024  # the client still gets the whole answer
    get(gw, "/api/big")
    assert up.count("/api/big") == 2
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and metric(gw, "gatewayd_cache_fill_bytes") != 0:
        time.sleep(0.05)
    assert metric(gw, "gatewayd_cache_fill_bytes") == 0
    assert (status_cache(gw) or {"entries": 0})["entries"] == 0
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="too_large_streamed"}') >= 1


def test_a_client_that_leaves_during_a_fill_leaves_no_entry_and_no_held_bytes(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    delay = 1.0
    up.rule("/api/cancel", headers=[("Cache-Control", "max-age=60")], delay=delay)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(b"GET /api/cancel HTTP/1.1\r\nhost: api.localhost\r\n\r\n")
        # The client leaves only once the upstream holds the request, so a fill really was under way.
        assert wait_until(lambda: up.count("/api/cancel") == 1), "the upstream never received the request"
        reached = time.monotonic()
    assert wait_until(lambda: metric(gw, "gatewayd_cache_fills_in_flight") == 0)
    # Wait until the upstream's answer would have been complete, so a fill finished for a client that is gone
    # would have been stored by now.
    time.sleep(max(0.0, reached + delay + 1.0 - time.monotonic()))
    assert metric(gw, "gatewayd_cache_fill_bytes") == 0
    assert metric(gw, "gatewayd_cache_fills_in_flight") == 0
    assert status_cache(gw)["entries"] == 0
    again = get(gw, "/api/cancel")
    assert again.status_code == 200 and "age" not in again.headers  # a plain miss, not an entry
    assert again.text == "/api/cancel#2" and up.count("/api/cancel") == 2


def test_entries_never_exceed_the_store_limits(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, store={"max_entries": 16}))
    for i in range(60):
        get(gw, f"/api/many/{i}")
        cache = status_cache(gw)
        assert cache["entries"] <= 16 and cache["bytes"] <= cache["max_total_bytes"]
    assert status_cache(gw)["entries"] == 16
    assert metric(gw, 'gatewayd_cache_evictions_total{reason="capacity"}') >= 44


# ---- invalidation ---------------------------------------------------------------------------------


def test_flush_of_one_route_and_of_the_store(start_gateway, up, port):
    config = cache_config(port, up.address)
    second = json.loads(json.dumps(config["spec"]["routes"][0]))
    second.update(id="other", matches=[{"path": {"type": "PathPrefix", "value": "/other"}, "methods": ["GET", "HEAD"]}])
    config["spec"]["routes"].append(second)
    gw = start_gateway(config)
    get(gw, "/api/a")
    get(gw, "/other/a")
    code, body = flush(gw, {"route_id": "api"})
    assert code == 200 and body["flushed_entries"] == 1 and body["route_id"] == "api"
    assert get(gw, "/api/a").text == "/api/a#2"  # refilled
    assert "age" in get(gw, "/other/a").headers  # the other route kept its entry
    code, body = flush(gw)
    assert code == 200 and body["flushed_entries"] == 2
    assert get(gw, "/other/a").text.endswith("#2")
    assert any(e.get("event") == "cache_flushed" for e in gw.lines())


def test_flush_refuses_an_unknown_route_a_big_body_and_bad_json(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    get(gw, "/api/x")
    assert flush(gw, {"route_id": "nope"})[0] == 404
    assert flush(gw, b"x" * 300)[0] == 413
    assert flush(gw, b"not json")[0] == 400
    assert flush(gw, {"route_id": 5})[0] == 400
    assert status_cache(gw)["entries"] == 1  # nothing changed


def test_a_reload_that_changes_the_route_makes_old_entries_unreachable_and_an_unrelated_one_keeps_them(start_gateway, up, port):
    config = cache_config(port, up.address)
    gw = start_gateway(config)
    get(gw, "/api/k")
    # Unrelated: the response header modifier of another policy is not part of the fingerprint here, a new
    # unbound policy is.
    unrelated = json.loads(json.dumps(config))
    unrelated["spec"]["policies"].append({"id": "spare", "kind": "ip_access", "allow": ["127.0.0.0/8"]})
    reload_to(gw, unrelated, 2)
    assert "age" in get(gw, "/api/k").headers
    # A different `revision` is a different fingerprint.
    revised = json.loads(json.dumps(config))
    revised["spec"]["policies"][0]["revision"] = 1
    reload_to(gw, revised, 3)
    r = get(gw, "/api/k")
    assert r.text == "/api/k#2" and "age" not in r.headers
    # A rejected reload changes nothing.
    broken = json.loads(json.dumps(revised))
    broken["spec"]["policies"][0]["ttl"] = {"default_seconds": 10, "max_seconds": 5}
    gw.write_config(broken)
    assert gw.admin("POST", "/v1/reload")[0] == 422
    assert "age" in get(gw, "/api/k").headers


def test_a_fill_that_started_before_a_flush_is_not_stored(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/race", headers=[("Cache-Control", "max-age=60")], delay=1.5)
    holder: list[str] = []
    t = threading.Thread(target=lambda: holder.append(get(gw, "/api/race").text))
    t.start()
    # The flush comes once the upstream has the request and before it answers.
    assert wait_until(lambda: up.count("/api/race") == 1), "the upstream never received the request"
    assert flush(gw)[0] == 200
    t.join()
    assert holder == ["/api/race#1"]
    assert get(gw, "/api/race").text == "/api/race#2"  # the fill of #1 was discarded


# ---- configuration --------------------------------------------------------------------------------


def test_a_partition_other_than_none_is_refused_until_identity_support_exists(start_gateway, up, port, tmp_path):
    config = cache_config(port, up.address, {"partition": "tenant"})
    path = tmp_path / "partition.json"
    path.write_text(json.dumps(config))
    result = subprocess.run([str(gatewayd_bin()), "serve", "--config", str(path)], capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert "CAPABILITY_UNAVAILABLE" in result.stderr + result.stdout


def test_the_store_resizes_and_is_enabled_by_a_reload_without_a_restart(start_gateway, up, port):
    plain = make_config(port, [backend("origin", up.address)])
    gw = start_gateway(plain)
    assert status_cache(gw) is None
    reload_to(gw, cache_config(port, up.address, store={"max_entries": 100}), 2)
    get(gw, "/api/e")
    assert status_cache(gw)["max_entries"] == 100
    reload_to(gw, cache_config(port, up.address, store={"max_entries": 50}), 3)
    assert status_cache(gw)["max_entries"] == 50
    reload_to(gw, plain, 4)
    assert status_cache(gw) is None


def h2c_get(port: int, path: str, count: int) -> list[dict]:
    """`count` GETs of `path` on one HTTP/2 connection without TLS; each answer's headers and body."""
    conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=True, header_encoding="utf-8"))
    conn.initiate_connection()
    answers: list[dict] = []
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(conn.data_to_send())
        for i in range(count):
            stream_id = 1 + 2 * i
            conn.send_headers(
                stream_id,
                [(":method", "GET"), (":scheme", "http"), (":authority", "api.localhost"), (":path", path)],
                end_stream=True,
            )
            sock.sendall(conn.data_to_send())
            answer: dict = {"body": b""}
            while not answer.get("ended"):
                data = sock.recv(65536)
                assert data, "connection closed"
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        answer["headers"] = dict(event.headers)
                    elif isinstance(event, h2.events.DataReceived):
                        answer["body"] += event.data
                        conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        answer["ended"] = True
                sock.sendall(conn.data_to_send())
            answers.append(answer)
    return answers


def test_a_hit_is_served_over_http2_with_the_same_body_and_an_age(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, http2=True))
    first, second = h2c_get(gw.port, "/api/h2", 2)
    assert first["headers"][":status"] == second["headers"][":status"] == "200"
    assert first["body"] == second["body"] == b"/api/h2#1"
    assert "age" not in first["headers"] and "age" in second["headers"]
    assert up.count("/api/h2") == 1


def test_a_client_conditional_request_is_answered_304_from_a_hit_without_the_upstream(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/cond", headers=[("Cache-Control", "max-age=60")], etag='"v1"')
    assert get(gw, "/api/cond").status_code == 200
    r = get(gw, "/api/cond", {"if-none-match": '"v1"'})
    assert r.status_code == 304 and r.content == b""
    assert get(gw, "/api/cond", {"if-none-match": '"other"'}).status_code == 200
    assert up.count("/api/cond") == 1


# ---- a hit is still subject to every policy, per request ----------------------------------------


def with_policy(config: dict, policy: dict) -> dict:
    """`config` with one more policy bound to the route, after the cache."""
    out = copy.deepcopy(config)
    out["spec"]["policies"].append(policy)
    out["spec"]["routes"][0]["policy_ids"].append(policy["id"])
    return out


def test_a_hit_is_still_refused_by_ip_access(start_gateway, up, port):
    config = cache_config(port, up.address)
    gw = start_gateway(config)
    assert get(gw, "/api/ip").text == "/api/ip#1"
    assert "age" in get(gw, "/api/ip").headers  # the entry is there and fresh
    # `ip_access` is not part of the route's fingerprint, so the entry survives the reload.
    reload_to(gw, with_policy(config, {"id": "deny-local", "kind": "ip_access", "deny": ["127.0.0.1/32"]}), 2)
    refused = get(gw, "/api/ip")
    assert refused.status_code == 403 and refused.json()["code"] == "ip_denied"
    assert "age" not in refused.headers
    assert up.count("/api/ip") == 1  # nothing went upstream either
    reload_to(gw, config, 3)
    again = get(gw, "/api/ip")
    assert again.status_code == 200 and "age" in again.headers and up.count("/api/ip") == 1


def test_a_hit_still_spends_the_rate_limit(start_gateway, up, port):
    limit = {"id": "limit", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 2, "key": "client_ip"}
    gw = start_gateway(with_policy(cache_config(port, up.address), limit))
    # The bucket refills one token a second, so the three requests must land within a short window; on a
    # runner that stalls in between, the bucket is left to fill again and the three are repeated.
    for attempt in range(4):
        path = f"/api/rl{attempt}"
        started = time.monotonic()
        first, second, third = (get(gw, path) for _ in range(3))
        if time.monotonic() - started < 0.8:
            break
        time.sleep(2.5)
    else:
        pytest.fail("three requests never landed within 0.8 seconds")
    assert (first.status_code, second.status_code) == (200, 200)
    assert "age" not in first.headers and "age" in second.headers  # a miss, then a hit
    assert third.status_code == 429  # the entry is fresh, and the limit still decides
    assert up.count(path) == 1


def test_a_hit_still_needs_a_valid_token(start_gateway, up, port, jwks, trust, signing_key):
    config = cache_config(port, up.address)
    gw = start_gateway(config, env=trust)
    assert get(gw, "/api/jwt").text == "/api/jwt#1"
    reload_to(gw, with_policy(config, jwt_policy(jwks.url)), 2)
    refused = get(gw, "/api/jwt")
    assert refused.status_code == 401 and refused.json()["code"] == "unauthorized"
    assert up.count("/api/jwt") == 1
    assert status_cache(gw)["entries"] == 1  # the entry is there, and still does not answer
    token = f"Bearer {signing_key.token('alice')}"
    # With a token the request is served, but it carries `Authorization`, so it bypasses the cache.
    ok = wait_for(lambda: (r := get(gw, "/api/jwt", {"authorization": token})).status_code == 200 and r)
    assert "age" not in ok.headers and ok.text == "/api/jwt#2"
    assert get(gw, "/api/jwt").status_code == 401  # and the stored entry never answers without one
    assert wait_until(
        lambda: any(e.get("cache_reason") == "authorization" for e in gw.access_log() if e["path"] == "/api/jwt")
    ), "the request that carried a token was not logged as a bypass"


def test_a_request_with_a_verified_identity_never_reads_or_fills_the_cache(
    start_gateway, up, port, jwks, trust, signing_key  # noqa: F811
):
    """E2b1: a route that authenticates with JWT, forwards the identity headers and authorizes by scope. Every
    request that carries a token is answered for that caller alone: nothing is stored for it, nothing is
    served from the cache, and the upstream sees the identity of this request only."""
    config = cache_config(port, up.address)
    config["spec"]["policies"] += [
        jwt_policy(jwks.url, identity={"forward": True}),
        {"id": "catalog-read", "kind": "authorization", "require": {"scopes_any": ["catalog:read"]}},
    ]
    config["spec"]["routes"][0]["policy_ids"] += ["jwt", "catalog-read"]
    gw = start_gateway(config, env=trust)

    def call(sub: str, scope: str, path: str = "/api/identity") -> httpx.Response:
        token = signing_key.token(sub, scope=scope)
        return get(gw, path, {"authorization": f"Bearer {token}"})

    first = wait_for(lambda: (r := call("alice", "catalog:read")).status_code == 200 and r)
    assert "age" not in first.headers and first.text == "/api/identity#1"
    assert up.headers_of()["x-zaaf-auth-consumer"] == ["jwt:alice"]
    second = call("bob", "catalog:read")
    # The second caller gets its own answer and its own identity; the first caller's answer was not stored.
    assert second.status_code == 200 and "age" not in second.headers and second.text == "/api/identity#2"
    assert up.headers_of()["x-zaaf-auth-consumer"] == ["jwt:bob"]
    assert up.count("/api/identity") == 2
    assert status_cache(gw)["entries"] == 0

    # A refusal by the authorization policy never reaches the upstream and is not stored either.
    refused = call("mallory", "catalog:write")
    assert refused.status_code == 403 and refused.json()["code"] == "forbidden"
    assert up.count("/api/identity") == 2
    assert status_cache(gw)["entries"] == 0
    # The reason a request with an identity did not use the cache is the credential it carried.
    entries = [e for e in logged(gw, "/api/identity", 3) if e.get("status") == 200]
    assert entries and all(e.get("cache") == "bypass" and e.get("cache_reason") == "authorization" for e in entries)


def test_a_hit_carries_the_cors_headers_of_this_request_and_the_upstream_never_sees_origin(start_gateway, up, port):
    gw = start_gateway(with_policy(cache_config(port, up.address), WEB))
    other = "http://localhost:5173"
    first = get(gw, "/api/cors", {"origin": APP})
    assert first.headers["access-control-allow-origin"] == APP and "age" not in first.headers
    second = get(gw, "/api/cors", {"origin": other})
    assert "age" in second.headers  # one stored entry for both origins
    assert second.headers["access-control-allow-origin"] == other  # this request's origin, not the first one's
    assert second.headers.get_list("vary") == ["Origin"]
    assert "access-control-allow-origin" not in get(gw, "/api/cors").headers  # no Origin, no CORS headers
    refused = get(gw, "/api/cors", {"origin": "https://evil.example"})
    assert "age" in refused.headers and "access-control-allow-origin" not in refused.headers
    assert up.count("/api/cors") == 1
    assert "origin" not in up.headers_of(0)  # the gateway removed it before the upstream saw the request


# ---- keys and bypasses ----------------------------------------------------------------------------


def raw_exchange(port: int, head: bytes) -> tuple[int, dict[str, str], bytes]:
    """One request sent byte for byte; the status, the lowercase headers and the body of the answer."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(head)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    top, _, body = data.partition(b"\r\n\r\n")
    lines = top.decode("latin-1").split("\r\n")
    headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
    return int(lines[0].split()[1]), headers, body


def test_a_request_with_two_host_lines_is_refused_and_never_gets_the_stored_answer(start_gateway, up, port):
    config = cache_config(port, up.address)
    config["spec"]["routes"][0]["hostnames"] = ["api.localhost", "other.localhost"]
    gw = start_gateway(config)
    assert get(gw, "/api/dup", {"host": "other.localhost"}).text == "/api/dup#1"
    # Routing reads the first line; a key built from the last would find the entry above. Pingora 0.9.1
    # refuses the request before the gateway sees it, so this checks that behaviour of the server. The
    # cache's own rule for a second Host line (bypass `host_mismatch`) is tested in `eligibility.rs`, where
    # it runs.
    status, _, body = raw_exchange(
        gw.port,
        b"GET /api/dup HTTP/1.1\r\nhost: api.localhost\r\nhost: other.localhost\r\nconnection: close\r\n\r\n",
    )
    assert status == 400, status
    assert b"#1" not in body
    assert up.count("/api/dup") == 1


def test_different_non_utf8_values_of_a_vary_header_do_not_share_an_entry(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, {"vary": ["x-v"]}))
    up.rule("/api/nv", headers=[("Cache-Control", "max-age=60"), ("Vary", "x-v")])

    def ask(value: bytes) -> bytes:
        head = b"GET /api/nv HTTP/1.1\r\nhost: api.localhost\r\nx-v: " + value + b"\r\nconnection: close\r\n\r\n"
        status, _, body = raw_exchange(gw.port, head)
        assert status == 200
        return body

    e9, e8 = ask(b"caf\xe9"), ask(b"caf\xe8")
    assert e9 != e8 and up.count("/api/nv") == 2  # two byte values, two entries
    assert ask(b"caf\xe9") == e9 and up.count("/api/nv") == 2  # the same bytes hit


def test_the_operators_lists_decide_what_bypasses_and_what_is_ignored(start_gateway, up, port):
    policy = {"bypass_query_params": ["session"], "bypass_request_headers": ["x-listed"], "ignore_request_headers": ["x-trace"]}
    gw = start_gateway(cache_config(port, up.address, policy))
    for path, headers, reason in [
        ("/api/l1?session=1", {}, "query_credential"),
        ("/api/l2", {"x-listed": "1"}, "listed_header"),
    ]:
        get(gw, path, headers)
        get(gw, path, headers)
        assert up.count(path) == 2, path
        assert {e["cache_reason"] for e in logged(gw, path, 2)} == {reason}
    # An ignored header neither bypasses nor changes the key.
    get(gw, "/api/l3", {"x-trace": "a"})
    assert "age" in get(gw, "/api/l3", {"x-trace": "b"}).headers and "age" in get(gw, "/api/l3").headers
    assert up.count("/api/l3") == 1


def test_a_listed_accept_encoding_bypasses_although_the_cache_reads_it_itself(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, {"bypass_request_headers": ["accept-encoding"]}))
    get(gw, "/api/ae", {"accept-encoding": "gzip"})
    get(gw, "/api/ae", {"accept-encoding": "gzip"})
    assert up.count("/api/ae") == 2
    assert {e["cache_reason"] for e in logged(gw, "/api/ae", 2)} == {"listed_header"}


def test_accept_encoding_classes_are_separate_entries(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    bodies = {}
    for name in ("gzip", "identity", "br"):
        bodies[name] = get(gw, "/api/enc", {"accept-encoding": name}).text
    assert len(set(bodies.values())) == 3 and up.count("/api/enc") == 3  # three classes, three entries
    for name, body in bodies.items():
        again = get(gw, "/api/enc", {"accept-encoding": name})
        assert again.text == body and "age" in again.headers, name
    assert up.count("/api/enc") == 3


def test_an_event_stream_request_bypasses_the_cache(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    get(gw, "/api/sse", {"accept": "text/event-stream"})
    get(gw, "/api/sse", {"accept": "text/event-stream"})
    assert up.count("/api/sse") == 2
    assert {e["cache_reason"] for e in logged(gw, "/api/sse", 2)} == {"stream"}


# ---- what is stored ------------------------------------------------------------------------------


def test_a_reflected_allow_origin_is_not_stored_and_a_wildcard_is(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/acao", headers=[("Cache-Control", "max-age=60"), ("Access-Control-Allow-Origin", "https://other.example")])
    up.rule("/api/star", headers=[("Cache-Control", "max-age=60"), ("Access-Control-Allow-Origin", "*")])
    for path in ("/api/acao", "/api/star"):
        get(gw, path)
        get(gw, path)
    assert up.count("/api/acao") == 2  # one caller's origin must not become every caller's
    assert up.count("/api/star") == 1
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="cors_reflected"}') >= 1


def test_a_404_is_stored_only_with_negative_caching(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/missing", status=404, headers=[("Cache-Control", "max-age=60")])
    get(gw, "/api/missing")
    get(gw, "/api/missing")
    assert up.count("/api/missing") == 2
    reload_to(gw, cache_config(port, up.address, {"ttl": {"negative_max_seconds": 3}}), 2)
    first = get(gw, "/api/missing")
    second = get(gw, "/api/missing")
    assert (first.status_code, second.status_code) == (404, 404) and "age" in second.headers
    assert up.count("/api/missing") == 3
    # The upstream asked for 60 seconds; the negative cap of 3 seconds is what counts.
    time.sleep(3.4)
    get(gw, "/api/missing")
    assert up.count("/api/missing") == 4


@pytest.mark.parametrize(
    "name, value",
    [
        ("Set-Cookie", f"sid={CANARY}"),
        ("Cache-Control", "private, max-age=60"),
        ("Cache-Control", "no-store"),
        ("Cache-Control", "no-cache"),
    ],
)
def test_a_304_that_cannot_refresh_removes_the_entry_and_does_not_loop(start_gateway, up, port, name, value):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/r304", headers=[("Cache-Control", "max-age=3")], etag='"v1"', not_modified_headers=[(name, value)])
    assert get(gw, "/api/r304").text == "/api/r304#1"
    time.sleep(3.4)
    revalidating = get(gw, "/api/r304")  # the 304 is answered from the stored body, once
    assert revalidating.text == "/api/r304#1" and up.count("/api/r304") == 2
    assert "if-none-match" in up.headers_of(1)
    # The entry is gone: the next request is a plain miss, not another revalidation.
    third = get(gw, "/api/r304")
    assert third.text == "/api/r304#3" and up.count("/api/r304") == 3
    assert "if-none-match" not in up.headers_of(2)
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="uncacheable_304"}') >= 1


# ---- explain, and the redaction of every reason ----------------------------------------------------


def explain(config: dict, tmp_path, *extra: str, output: str = "json") -> subprocess.CompletedProcess:
    path = tmp_path / "explain.json"
    path.write_text(json.dumps(config))
    args = ["explain", "--config", str(path), "--host", "api.localhost", "--method", "GET", "--path", "/api/x", "--output", output]
    return subprocess.run([str(gatewayd_bin()), *args, *extra], capture_output=True, text=True, timeout=30)


def test_explain_names_the_reason_a_request_would_not_use_the_cache(up, port, tmp_path):
    config = cache_config(port, up.address)
    plain = json.loads(explain(config, tmp_path).stdout)["cache"]
    assert plain["lookup"] is True and plain["bypass_reason"] is None and plain["policy_id"] == "cache"
    for header, reason in [
        (f"Authorization: Bearer {CANARY}", "authorization"),
        (f"Cookie: sid={CANARY}", "cookie"),
        (f"X-Api-Key: {CANARY}", "unknown_header"),
        ("Range: bytes=0-1", "range"),
    ]:
        out = explain(config, tmp_path, "--header", header)
        assert out.returncode == 0, out.stderr
        body = json.loads(out.stdout)["cache"]
        assert (body["lookup"], body["bypass_reason"]) == (False, reason), header
        assert CANARY not in out.stdout + out.stderr  # the reason is named, the value never is
    text = explain(config, tmp_path, "--header", "Authorization: x", output="text")
    assert "cache: the request would not use the cache, authorization" in text.stdout
    assert "cache: the request would be looked up" in explain(config, tmp_path, output="text").stdout
    # A route with no cache policy has no cache block at all.
    uncached = cache_config(port, up.address)
    uncached["spec"]["routes"][0]["policy_ids"] = []
    assert "cache" not in json.loads(explain(uncached, tmp_path).stdout)


def test_no_secret_reaches_the_log_the_metrics_or_the_status_for_any_reason(start_gateway, up, port):
    policy = {"vary": ["x-v"], "bypass_request_headers": ["x-listed"], "bypass_query_params": ["session"]}
    gw = start_gateway(cache_config(port, up.address, policy))
    c = CANARY
    requests = {  # path: (method, headers, body, expected reason)
        "method": ("PUT", {"x-token": c}, None, "method"),
        "stream": ("GET", {"accept": "text/event-stream", "x-token": c}, None, "stream"),
        "request_body": ("GET", {}, c.encode(), "request_body"),
        "range": ("GET", {"range": f"bytes=0-1,{c}"}, None, "range"),
        "precondition": ("GET", {"if-match": f'"{c}"'}, None, "precondition"),
        "request_no_store": ("GET", {"cache-control": f"no-store, {c}"}, None, "request_no_store"),
        "authorization": ("GET", {"authorization": f"Bearer {c}"}, None, "authorization"),
        "cookie": ("GET", {"cookie": f"sid={c}"}, None, "cookie"),
        "origin": ("GET", {"origin": f"https://{c}.example"}, None, "origin"),
        "listed_header": ("GET", {"x-listed": c}, None, "listed_header"),
        "unknown_header": ("GET", {"x-api-key": c}, None, "unknown_header"),
        "query_credential": ("GET", {}, None, "query_credential"),
        "method_override": ("GET", {"x-http-method-override": c}, None, "method_override"),
        "vary_value_too_long": ("GET", {"x-v": c * 20}, None, "vary_value_too_long"),
        "accept_encoding": ("GET", {"accept-encoding": ", ".join(f"{c}{i}" for i in range(20))}, None, "accept_encoding"),
    }
    seen = {}
    for name, (method, headers, body, reason) in requests.items():
        path = f"/api/canary/{name}" + (f"?session={c}&access_token={c}" if name == "query_credential" else "")
        with httpx.Client(timeout=10) as client:
            client.request(method, f"{gw.url}{path}", headers={**HOST, **headers}, content=body)
        seen[name] = (path, reason)
    # Responses that are refused for storage, each with the canary in the part that decides it.
    for name, headers in {
        "set_cookie": [("Cache-Control", "max-age=60"), ("Set-Cookie", f"sid={c}")],
        "private": [("Cache-Control", f"private, max-age=60, x-{c}=1")],
        "no_store": [("Cache-Control", f"no-store, x-{c}=1")],
        "vary_star": [("Cache-Control", "max-age=60"), ("Vary", "*"), ("X-Echo", c)],
        "cors_reflected": [("Cache-Control", "max-age=60"), ("Access-Control-Allow-Origin", f"https://{c}.example")],
    }.items():
        up.rule(f"/api/canary/{name}", headers=headers)
        get(gw, f"/api/canary/{name}")
        get(gw, f"/api/canary/{name}")
        logged(gw, f"/api/canary/{name}", 2)  # both lines are written before the log is read below
    for name, (path, reason) in seen.items():
        entry = logged(gw, path, 1)[-1]
        assert (entry["cache"], entry["cache_reason"]) == ("bypass", reason), name
    flushed = flush(gw)
    assert flushed[0] == 200
    code, status = gw.admin("GET", "/v1/status")
    assert code == 200
    everything = gw.log_path.read_text() + gw.metrics() + json.dumps(status) + json.dumps(flushed[1])
    assert c not in everything
    for reason in ("set_cookie", "private", "no_store", "vary_star", "cors_reflected"):
        assert metric(gw, f'gatewayd_cache_not_stored_total{{reason="{reason}"}}') >= 1, reason


# ---- the coding of a stored answer, a 304 through the modifier, and a stale entry --------------------


PLAIN = b"a body only a client that takes gzip can read"
GZIPPED = gzip.compress(PLAIN)


def wait_until(predicate, timeout: float = 15.0, interval: float = 0.05):
    """The first truthy value of `predicate()`, polled until `timeout`; the last value on a timeout."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


def test_an_answer_the_request_cannot_decode_is_not_stored_and_an_entry_is_never_shared_across_codings(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/gz", headers=[("Cache-Control", "max-age=60"), ("Content-Encoding", "gzip")], body=GZIPPED)
    # A client that takes gzip fills the entry, and the next one of its class is served from it.
    assert get(gw, "/api/gz", {"accept-encoding": "gzip"}).content == PLAIN  # the client library decodes it
    again = get(gw, "/api/gz", {"accept-encoding": "gzip"})
    assert "age" in again.headers and up.count("/api/gz") == 1
    # `identity` and a coding the cache does not know (ignored for the key) are other classes: the stored
    # gzip answer is never handed to them, and what they are sent upstream is not stored under their key.
    for name in ("identity", "x-unknown-coding"):
        before = up.count("/api/gz")
        for _ in range(2):
            r = get(gw, "/api/gz", {"accept-encoding": name})
            assert r.status_code == 200 and "age" not in r.headers, name
        assert up.count("/api/gz") == before + 2, name
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="encoding_not_accepted"}') >= 4
    refused = [e for e in logged(gw, "/api/gz", 6) if e.get("cache_reason") == "encoding_not_accepted"]
    assert len(refused) >= 4 and {e["cache"] for e in refused} == {"miss"}
    # The gzip class still has its entry.
    assert "age" in get(gw, "/api/gz", {"accept-encoding": "gzip"}).headers
    # A class that also forbids identity is a key of its own, not the entry above.
    before = up.count("/api/gz")
    no_identity = {"accept-encoding": "gzip, identity;q=0"}
    assert "age" not in get(gw, "/api/gz", no_identity).headers and up.count("/api/gz") == before + 1
    assert "age" in get(gw, "/api/gz", no_identity).headers and up.count("/api/gz") == before + 1
    # A class that forbids identity cannot take an answer without a coding either.
    up.rule("/api/plain", headers=[("Cache-Control", "max-age=60")])
    for _ in range(2):
        assert "age" not in get(gw, "/api/plain", {"accept-encoding": "identity;q=0"}).headers
    assert up.count("/api/plain") == 2
    assert "age" in (get(gw, "/api/plain", {"accept-encoding": "gzip"}), get(gw, "/api/plain", {"accept-encoding": "gzip"}))[1].headers


def test_a_304_is_judged_after_the_response_header_modifier_and_the_modifier_runs_once(start_gateway, up, port):
    config = cache_config(port, up.address)
    config["spec"]["routes"][0]["filters"] = [{
        "type": "response_header_modifier",
        "set": [{"name": "cache-control", "value": "public, max-age=3"}],
        "add": [{"name": "x-edge", "value": "once"}],
    }]
    gw = start_gateway(config)
    # The upstream calls both its answers private; only the route's modifier makes them shareable.
    up.rule("/api/mod", headers=[("Cache-Control", "private")], etag='"v1"', not_modified_headers=[("Cache-Control", "private")])
    first = get(gw, "/api/mod")
    assert first.text == "/api/mod#1" and first.headers.get_list("x-edge") == ["once"]
    assert "age" in get(gw, "/api/mod").headers and up.count("/api/mod") == 1  # stored: the modifier decided
    time.sleep(3.4)
    revalidated = get(gw, "/api/mod")
    assert revalidated.status_code == 200 and revalidated.text == "/api/mod#1"  # the stored body, after a 304
    assert up.count("/api/mod") == 2 and up.headers_of()["if-none-match"] == ['"v1"']
    assert revalidated.headers.get_list("x-edge") == ["once"]  # applied once, not once for the 200 and once for the 304
    assert revalidated.headers.get_list("cache-control") == ["public, max-age=3"]
    # The 304 refreshed the entry: it is fresh again and answers without the upstream.
    hit = get(gw, "/api/mod")
    assert hit.text == "/api/mod#1" and "age" in hit.headers and up.count("/api/mod") == 2
    assert hit.headers.get_list("x-edge") == ["once"]
    assert [e["cache"] for e in logged(gw, "/api/mod", 4)] == ["miss", "hit", "revalidated", "hit"]
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="uncacheable_304"}') == 0


def test_a_stale_entry_goes_when_the_origin_answers_no_store_and_stays_through_a_server_error(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    stored = {"headers": [("Cache-Control", "max-age=3")], "etag": '"v1"'}
    # No-store: the origin no longer stands behind the stored answer, so it is removed.
    up.rule("/api/gone", **stored)
    assert get(gw, "/api/gone").text == "/api/gone#1"
    assert wait_until(lambda: status_cache(gw)["entries"] == 1)
    time.sleep(3.4)
    up.rule("/api/gone", headers=[("Cache-Control", "no-store")], body=b"now private")
    answer = get(gw, "/api/gone")
    assert answer.status_code == 200 and answer.text == "now private"
    assert "if-none-match" in up.headers_of(1)  # it revalidated the stale entry first
    assert wait_until(lambda: status_cache(gw)["entries"] == 0), status_cache(gw)
    # Even when the origin goes back to its old answer, nothing is revalidated from the removed entry.
    up.rule("/api/gone", **stored)
    assert get(gw, "/api/gone").text == "/api/gone#3"
    assert "if-none-match" not in up.headers_of(2)
    # A server error says nothing about the resource: the stale entry stays and is revalidated afterwards.
    up.rule("/api/kept", **stored)
    assert get(gw, "/api/kept").text == "/api/kept#1"
    entries = status_cache(gw)["entries"]
    time.sleep(3.4)
    up.rule("/api/kept", status=503, headers=[("Cache-Control", "max-age=60")], body=b"unavailable")
    failed = get(gw, "/api/kept")
    assert failed.status_code == 503 and failed.text == "unavailable"
    assert status_cache(gw)["entries"] == entries
    up.rule("/api/kept", **stored)
    back = get(gw, "/api/kept")
    assert back.status_code == 200 and back.text == "/api/kept#1"  # the stored body, after a 304
    assert up.headers_of()["if-none-match"] == ['"v1"']
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="no_store"}') >= 1


def test_flush_reads_its_length_strictly_and_a_flush_of_nothing_is_logged_once(start_gateway, up, port):
    gw = start_gateway(make_config(port, [backend("origin", up.address)]))  # no cache anywhere

    def raw_flush(*length_lines: str, body: bytes = b"{}") -> int:
        head = "POST /v1/cache/flush HTTP/1.1\r\nhost: gatewayd\r\nconnection: close\r\n" + "".join(f"{l}\r\n" for l in length_lines)
        return gw.admin("POST", "/v1/cache/flush", raw=head.encode() + b"\r\n" + body)[0]

    def events() -> list[dict]:
        return [e for e in gw.lines() if e.get("event") == "cache_flushed"]

    for lines in (["content-length: 2", "content-length: 3"], ["content-length: +2"], ["content-length: 2a"], ["content-length: "], ["content-length: 0x2"]):
        assert raw_flush(*lines) == 400, lines
    assert raw_flush("content-length: 257", body=b"x" * 257) == 413
    assert flush(gw, {"route_id": "nope"})[0] == 404
    assert events() == []  # nothing was flushed, so nothing is on record
    assert raw_flush("content-length: 2", "content-length: 2") == 200  # copies that agree are one length
    code, body = flush(gw)
    assert code == 200 and body["flushed_entries"] == 0
    seen = wait_until(lambda: len(events()) == 2 and events())
    assert [(e["scope"], e["entries"], e["bytes"]) for e in seen] == [("store", 0, 0)] * 2
