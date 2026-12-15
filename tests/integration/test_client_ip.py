"""Listener `client_ip`: the client a trusted proxy reports, fallbacks, and
spoofing (E1a, spec sections 2.5 and 11.1, FR-34).

On loopback the test client is the TCP peer 127.0.0.1. A listener that trusts
127.0.0.0/8 makes the test client a trusted proxy whose X-Forwarded-For (or
Forwarded) simulates remote clients; one that trusts only 192.0.2.0/24 makes
it an untrusted peer."""

from __future__ import annotations

import socket
import time

import httpx
import pytest

from conftest import backend, make_config

HOST = {"host": "api.localhost"}
TRUSTED = {"trusted_proxies": ["127.0.0.0/8"], "max_hops": 2}
UNTRUSTED = {"trusted_proxies": ["192.0.2.0/24"]}


def edge_config(port: int, upstream: str, *, client_ip: dict | None = None,
                policies: list[dict] | None = None, bound: list[str] | None = None) -> dict:
    """`make_config` with the listener's `client_ip` and the route's policies."""
    config = make_config(port, [backend("echo", upstream)])
    if client_ip is not None:
        config["spec"]["listeners"][0]["client_ip"] = client_ip
    config["spec"]["policies"] = policies or []
    config["spec"]["routes"][0]["policy_ids"] = bound or []
    return config


def ip_access(policy_id: str, allow: list[str] | None = None, deny: list[str] | None = None) -> dict:
    policy: dict = {"id": policy_id, "kind": "ip_access"}
    if allow is not None:
        policy["allow"] = allow
    if deny is not None:
        policy["deny"] = deny
    return policy


def send(gw, path: str, headers: list[tuple[str, str]] | None = None) -> httpx.Response:
    """GET `path` with repeated header lines kept in order."""
    with httpx.Client(timeout=10) as c:
        return c.get(f"{gw.url}{path}", headers=[("host", "api.localhost"), *(headers or [])])


def upstream_values(response: httpx.Response, name: str) -> list[str]:
    """Every value of header `name` the echo upstream received."""
    return [v for k, v in response.json()["headers"] if k == name]


def log_line(gw, path: str) -> dict:
    """The access-log line of the request for `path`."""
    lines = gw.access_log(until=lambda entries: any(e["path"] == path for e in entries))
    return next(e for e in lines if e["path"] == path)


def sample(text: str, series: str) -> float | None:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def scrape_until(gw, done, timeout: float = 20.0) -> str:
    deadline = time.monotonic() + timeout
    while True:
        text = gw.metrics()
        if done(text) or time.monotonic() >= deadline:
            return text
        time.sleep(0.05)


def test_trusted_chain_resolves_client(start_gateway, echo, port):
    gw = start_gateway(edge_config(port, echo().address, client_ip=TRUSTED))
    r = send(gw, "/api/one", [
        ("x-forwarded-for", "garbage, 203.0.113.7"),
        ("x-forwarded-for", "127.0.0.9"),
        ("forwarded", "for=6.6.6.6"),
        ("x-real-ip", "6.6.6.6"),
    ])
    assert r.status_code == 200
    # The client, the trusted hop to its right, then the peer; entries left of
    # the client are dropped and never parsed.
    assert upstream_values(r, "x-forwarded-for") == ["203.0.113.7, 127.0.0.9, 127.0.0.1"]
    assert upstream_values(r, "forwarded") == []
    assert upstream_values(r, "x-real-ip") == []
    line = log_line(gw, "/api/one")
    assert (line["client_ip"], line["peer_ip"]) == ("203.0.113.7", "127.0.0.1")
    assert "client_ip_fallback" not in line

    # No header from a trusted peer: the peer is the client, no fallback.
    r = send(gw, "/api/two")
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    line = log_line(gw, "/api/two")
    assert (line["client_ip"], line["peer_ip"]) == ("127.0.0.1", "127.0.0.1")
    assert "client_ip_fallback" not in line


def test_forwarded_header_mode(start_gateway, echo, port):
    gw = start_gateway(edge_config(port, echo().address, client_ip={**TRUSTED, "header": "forwarded"}))
    r = send(gw, "/api/fwd", [
        ("forwarded", 'for=6.6.6.6, For="[2001:db8::7]:4711";proto=https'),
        ("x-forwarded-for", "198.51.100.1"),
    ])
    assert r.status_code == 200
    # X-Forwarded-For is ignored in this mode; the upstream never gets Forwarded.
    assert upstream_values(r, "x-forwarded-for") == ["2001:db8::7, 127.0.0.1"]
    assert upstream_values(r, "forwarded") == []
    line = log_line(gw, "/api/fwd")
    assert (line["client_ip"], line["peer_ip"]) == ("2001:db8::7", "127.0.0.1")

    # Each line is tokenised on its own: a client's broken line does not
    # spoil the line the proxy appended after it (owner decision B).
    r = send(gw, "/api/fwd-lines", [("forwarded", 'for="x'), ("forwarded", "for=203.0.113.9")])
    assert upstream_values(r, "x-forwarded-for") == ["203.0.113.9, 127.0.0.1"]
    line = log_line(gw, "/api/fwd-lines")
    assert line["client_ip"] == "203.0.113.9" and "client_ip_fallback" not in line
    # Appended on the same line, the broken quote makes the line malformed.
    r = send(gw, "/api/fwd-same", [("forwarded", 'for="x, for=203.0.113.9')])
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    line = log_line(gw, "/api/fwd-same")
    assert (line["client_ip"], line["client_ip_fallback"]) == ("127.0.0.1", "malformed")


def test_too_many_hops_and_malformed_fall_back_and_are_counted(start_gateway, echo, port):
    gw = start_gateway(edge_config(port, echo().address, client_ip={**TRUSTED, "max_hops": 1}))
    hops = send(gw, "/api/hops", [("x-forwarded-for", "203.0.113.7, 127.0.0.9")])
    malformed = send(gw, "/api/bad", [("x-forwarded-for", "203.0.113.7, unknown")])
    for r in (hops, malformed):
        assert r.status_code == 200
        assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    for path, reason in (("/api/hops", "too_many_hops"), ("/api/bad", "malformed")):
        line = log_line(gw, path)
        assert (line["client_ip"], line["peer_ip"]) == ("127.0.0.1", "127.0.0.1")
        assert line["client_ip_fallback"] == reason
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_client_ip_fallbacks_total{listener="http",reason="malformed"}') == 1)
    assert sample(text, 'gatewayd_client_ip_fallbacks_total{listener="http",reason="too_many_hops"}') == 1
    assert sample(text, 'gatewayd_client_ip_fallbacks_total{listener="http",reason="malformed"}') == 1


def test_untrusted_peer_cannot_spoof_xff_into_an_allow_list(start_gateway, echo, port):
    policies = [ip_access("office", allow=["203.0.113.0/24"])]
    gw = start_gateway(edge_config(port, echo().address, client_ip=UNTRUSTED, policies=policies, bound=["office"]))
    r = send(gw, "/api/spoof", [("x-forwarded-for", "203.0.113.7"), ("forwarded", "for=203.0.113.7")])
    assert r.status_code == 403
    assert r.json()["code"] == "ip_denied"
    line = log_line(gw, "/api/spoof")
    assert (line["client_ip"], line["peer_ip"]) == ("127.0.0.1", "127.0.0.1")
    assert line["policy"] == "ip_denied" and line["backend_id"] is None

    # The same request from a trusted proxy is admitted: the allow list works.
    gw.write_config(edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["office"]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    assert send(gw, "/api/spoof", [("x-forwarded-for", "203.0.113.7")]).status_code == 200


def test_forced_fallback_is_denied_by_allow_lists(start_gateway, echo, port):
    # The trusted proxy's own address is in the allow list, yet a fallback
    # client (the proxy itself) never matches it.
    policies = [ip_access("office", allow=["127.0.0.0/8", "203.0.113.0/24"])]
    gw = start_gateway(edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["office"]))
    assert send(gw, "/api/ok", [("x-forwarded-for", "203.0.113.7")]).status_code == 200
    for value in ("unknown", "203.0.113.7, _hidden", "203.0.113.7, 127.0.0.8, 127.0.0.9"):
        r = send(gw, "/api/forced", [("x-forwarded-for", value)])
        assert r.status_code == 403, value
        assert r.json()["code"] == "ip_denied", value
    # A deny-only policy refuses a fallback client too, although the proxy
    # itself is not denied (owner decision A).
    deny_only = [ip_access("block", deny=["198.51.100.0/24"])]
    gw.write_config(edge_config(port, echo().address, client_ip=TRUSTED, policies=deny_only, bound=["block"]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    assert send(gw, "/api/ok", [("x-forwarded-for", "203.0.113.7")]).status_code == 200
    assert send(gw, "/api/denied", [("x-forwarded-for", "198.51.100.9")]).status_code == 403
    for value in ("unknown", "198.51.100.9, _hidden", "198.51.100.9, 127.0.0.8, 127.0.0.9"):
        r = send(gw, "/api/forced", [("x-forwarded-for", value)])
        assert r.status_code == 403, value
        assert r.json()["code"] == "ip_denied", value
    # The same in Forwarded mode: a denied client who breaks the line its
    # proxy appends to is refused, and one who sends a broken line of its
    # own is resolved and refused by deny.
    forwarded = {**TRUSTED, "header": "forwarded"}
    gw.write_config(edge_config(port, echo().address, client_ip=forwarded, policies=deny_only, bound=["block"]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 3, body
    assert send(gw, "/api/ok", [("forwarded", "for=203.0.113.7")]).status_code == 200
    for lines in ([("forwarded", 'for="x, for=198.51.100.9')],
                  [("forwarded", 'for="x'), ("forwarded", "for=198.51.100.9")]):
        r = send(gw, "/api/forced", lines)
        assert r.status_code == 403, lines
        assert r.json()["code"] == "ip_denied", lines


def test_spoofed_xff_does_not_change_rate_limit_key_or_identity(start_gateway, echo, port):
    limit = {"id": "ip", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 2, "key": "client_ip"}
    gw = start_gateway(edge_config(port, echo().address, client_ip=UNTRUSTED, policies=[limit], bound=["ip"]))
    # Untrusted peer: every request is keyed by the peer, whatever it claims.
    statuses = []
    for i in range(20):
        r = send(gw, f"/api/u{i}", [("x-forwarded-for", f"203.0.113.{i + 1}"), ("forwarded", f"for=203.0.113.{i + 1}")])
        if i == 0:
            # The untrusted peer's headers are replaced, not passed on.
            assert r.status_code == 200
            assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
            assert upstream_values(r, "forwarded") == []
        statuses.append(r.status_code)
        if statuses[-1] == 429:
            break
    assert statuses[-1] == 429, statuses
    line = log_line(gw, "/api/u0")
    assert line["client_ip"] == "127.0.0.1"
    assert line["jwt_policy"] is None  # an IP is never an identity

    # Trusted proxy: each resolved client has its own bucket.
    gw.write_config(edge_config(port, echo().address, client_ip=TRUSTED, policies=[limit], bound=["ip"]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    statuses = []
    for i in range(20):
        statuses.append(send(gw, f"/api/a{i}", [("x-forwarded-for", "203.0.113.7")]).status_code)
        if statuses[-1] == 429:
            break
    assert statuses[-1] == 429, statuses
    assert send(gw, "/api/b", [("x-forwarded-for", "203.0.113.8")]).status_code == 200


def test_dual_stack_listener_normalises_ipv4_mapped_peers(start_gateway, echo, port):
    """On a `[::]` listener the OS reports an IPv4 client as ::ffff:a.b.c.d;
    the gateway logs, keys and forwards it as a.b.c.d (spec section 8.2)."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::", 0))
    except OSError:
        pytest.skip("no IPv6 on this host")
    config = edge_config(port, echo().address)
    config["spec"]["listeners"][0]["address"] = f"[::]:{port}"
    gw = start_gateway(config)
    r = send(gw, "/api/mapped")
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    line = log_line(gw, "/api/mapped")
    assert (line["client_ip"], line["peer_ip"]) == ("127.0.0.1", "127.0.0.1")
