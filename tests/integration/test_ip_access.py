"""Policy `ip_access`: IPv4 and IPv6, deny precedence, empty allow, and
several policies as an intersection (E1a, spec sections 2.6 and 11.1, FR-34)."""

from __future__ import annotations

import socket

import httpx
import pytest

from test_client_ip import TRUSTED, edge_config, ip_access, log_line, sample, scrape_until, send


def reload_to(gw, config: dict, generation: int) -> None:
    gw.write_config(config)
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == generation, body


def assert_ip_denied(r: httpx.Response) -> None:
    """The 403 `ip_denied` answer: JSON body, no-store, matching request id."""
    assert r.status_code == 403
    assert r.json() == {"code": "ip_denied", "request_id": r.headers["x-request-id"]}
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-type"] == "application/json"


def ipv6_loopback() -> bool:
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
    except OSError:
        return False
    return True


def test_ipv4_allow_and_deny(start_gateway, echo, port):
    upstream = echo().address
    allowed = edge_config(port, upstream, policies=[ip_access("lan", allow=["127.0.0.0/8"])], bound=["lan"])
    gw = start_gateway(allowed)
    r = send(gw, "/api/in")
    assert r.status_code == 200
    line = log_line(gw, "/api/in")
    assert line["policy"] == "allowed" and line["client_ip"] == "127.0.0.1"

    reload_to(gw, edge_config(port, upstream, policies=[ip_access("lan", allow=["192.0.2.0/24"])], bound=["lan"]), 2)
    r = send(gw, "/api/out")
    assert_ip_denied(r)
    line = log_line(gw, "/api/out")
    assert (line["status"], line["error"], line["policy"]) == (403, "ip_denied", "ip_denied")
    # Refused before any upstream was chosen.
    assert line["backend_id"] is None and line["upstream"] is None
    assert line["jwt_policy"] is None
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_ip_denied_total{route="api"}') == 1)
    assert sample(text, 'gatewayd_ip_denied_total{route="api"}') == 1
    assert sample(text, 'gatewayd_requests_total{route="api",status_class="4xx",error="ip_denied"}') == 1

    reload_to(gw, edge_config(port, upstream, policies=[ip_access("lan", deny=["127.0.0.1/32"])], bound=["lan"]), 3)
    assert_ip_denied(send(gw, "/api/denied"))


@pytest.mark.skipif(not ipv6_loopback(), reason="no IPv6 loopback on this host")
def test_ipv6_listener(start_gateway, echo, port):
    config = edge_config(port, echo().address, policies=[ip_access("v6", allow=["::1"])], bound=["v6"])
    config["spec"]["listeners"][0]["address"] = f"[::1]:{port}"
    gw = start_gateway(config)
    url = f"http://[::1]:{port}"
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{url}/api/v6", headers={"host": "api.localhost"})
    assert r.status_code == 200
    assert [v for k, v in r.json()["headers"] if k == "x-forwarded-for"] == ["::1"]
    line = log_line(gw, "/api/v6")
    assert (line["client_ip"], line["peer_ip"]) == ("::1", "::1")

    # 0.0.0.0/0 holds no IPv6 address: an IPv4-only allow list refuses ::1.
    v4_only = edge_config(port, echo().address, policies=[ip_access("v6", allow=["0.0.0.0/0"])], bound=["v6"])
    v4_only["spec"]["listeners"][0]["address"] = f"[::1]:{port}"
    reload_to(gw, v4_only, 2)
    with httpx.Client(timeout=10) as c:
        assert_ip_denied(c.get(f"{url}/api/v6", headers={"host": "api.localhost"}))


def test_deny_wins_over_allow(start_gateway, echo, port):
    policies = [ip_access("lan", allow=["127.0.0.0/8"], deny=["127.0.0.1"])]
    gw = start_gateway(edge_config(port, echo().address, policies=policies, bound=["lan"]))
    assert_ip_denied(send(gw, "/api/x"))

    # Through a trusted proxy: the same range in allow and deny, deny wins.
    policies = [ip_access("office", allow=["203.0.113.0/24"], deny=["203.0.113.66"])]
    reload_to(gw, edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["office"]), 2)
    assert send(gw, "/api/x", [("x-forwarded-for", "203.0.113.65")]).status_code == 200
    assert_ip_denied(send(gw, "/api/x", [("x-forwarded-for", "203.0.113.66")]))


def test_empty_allow_admits_everyone_not_denied(start_gateway, echo, port):
    policies = [ip_access("block", deny=["192.0.2.0/24", "2001:db8::/32"])]
    gw = start_gateway(edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["block"]))
    assert send(gw, "/api/x").status_code == 200
    assert send(gw, "/api/x", [("x-forwarded-for", "203.0.113.7")]).status_code == 200
    assert send(gw, "/api/x", [("x-forwarded-for", "[2001:db9::1]:80")]).status_code == 200
    assert_ip_denied(send(gw, "/api/x", [("x-forwarded-for", "192.0.2.5")]))
    assert_ip_denied(send(gw, "/api/x", [("x-forwarded-for", "2001:db8::5")]))
    # An IPv4-mapped client is compared as IPv4.
    assert_ip_denied(send(gw, "/api/x", [("x-forwarded-for", "::ffff:192.0.2.5")]))
    # A forced fallback (malformed or too_many_hops) is refused by a
    # deny-only policy too, although the proxy 127.0.0.1 is not denied.
    for value in ("unknown", "192.0.2.5, _hidden", "192.0.2.5, 127.0.0.8, 127.0.0.9"):
        assert_ip_denied(send(gw, "/api/fallback", [("x-forwarded-for", value)]))
    line = log_line(gw, "/api/fallback")
    assert (line["client_ip"], line["client_ip_fallback"], line["policy"]) == ("127.0.0.1", "malformed", "ip_denied")


def test_two_policies_are_an_intersection(start_gateway, echo, port):
    policies = [ip_access("wide", allow=["203.0.113.0/24"]), ip_access("narrow", allow=["203.0.113.0/25"])]
    gw = start_gateway(edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["wide", "narrow"]))
    assert send(gw, "/api/in", [("x-forwarded-for", "203.0.113.7")]).status_code == 200
    assert_ip_denied(send(gw, "/api/out", [("x-forwarded-for", "203.0.113.200")]))
    assert_ip_denied(send(gw, "/api/out", [("x-forwarded-for", "198.51.100.1")]))
