"""API version routing with the shipped example (E1b, spec section 6): the
path-prefix versions rewrite to unversioned upstream paths, the header version
wins over the path default, and a rewrite never re-routes."""

from __future__ import annotations

import json

import httpx
import pytest

from conftest import METRICS_ADDRESS, REPO, admin_socket_path
from test_client_ip import log_line

HOST = "api.example.com"


def versioning_config(port: int, v1, v2) -> dict:
    """examples/standalone/gateway-versioning.json on a free port, with the
    two echo upstreams as `orders-v1` and `orders-v2` and no JWT policy (its
    issuer is a placeholder)."""
    config = json.loads((REPO / "examples" / "standalone" / "gateway-versioning.json").read_text())
    spec = config["spec"]
    spec["listeners"][0]["address"] = f"127.0.0.1:{port}"
    spec["admin"]["socket_path"] = admin_socket_path()
    spec["telemetry"]["metrics_address"] = METRICS_ADDRESS
    for backend, upstream in zip(spec["backends"], (v1, v2)):
        backend["endpoints"][0]["address"] = upstream.address
    spec["policies"] = []
    for route in spec["routes"]:
        route["policy_ids"] = []
    return config


@pytest.fixture
def versioned(start_gateway, echo, port):
    gw = start_gateway(versioning_config(port, echo("orders-v1"), echo("orders-v2")))
    return gw


def call(gw, path: str, headers: list[tuple[str, str]] | None = None, method: str = "GET") -> httpx.Response:
    with httpx.Client(timeout=10) as c:
        return c.request(method, f"{gw.url}{path}", headers=[("host", HOST), *(headers or [])])


def received(r: httpx.Response) -> tuple[str, str, list[str]]:
    body = r.json()
    return body["upstream"], body["path"], [v for k, v in body["headers"] if k == "api-version"]


def test_version_in_the_path_is_rewritten_to_the_unversioned_upstream_path(versioned):
    assert received(call(versioned, "/v1/orders/7")) == ("orders-v1", "/orders/7", [])
    assert received(call(versioned, "/v2/orders/7?x=1")) == ("orders-v2", "/orders/7?x=1", [])
    assert received(call(versioned, "/v1/orders")) == ("orders-v1", "/orders", [])
    post = call(versioned, "/v2/orders", method="POST")
    assert post.status_code == 200 and received(post)[:2] == ("orders-v2", "/orders")
    line = log_line(versioned, "/v2/orders/7")
    assert (line["route_id"], line["backend_id"]) == ("orders-v2", "orders-v2")
    assert (line["original_path"], line["effective_path"]) == ("/v2/orders/7", "/orders/7")


def test_version_in_a_header_wins_over_the_path_default(versioned):
    # `orders-v2-header` and `orders-default` match the same prefix; the one
    # with a header predicate wins, and it strips the selector.
    assert received(call(versioned, "/orders/7", [("api-version", "2")])) == ("orders-v2", "/orders/7", [])
    line = log_line(versioned, "/orders/7")
    assert line["route_id"] == "orders-v2-header"
    # neither route rewrites the path
    assert "original_path" not in line and "effective_path" not in line


def test_no_version_and_unknown_versions_use_the_default_route(versioned):
    assert received(call(versioned, "/orders/7")) == ("orders-v1", "/orders/7", [])
    # No route asks for 3: the default route serves it and the header is not removed.
    assert received(call(versioned, "/orders/8", [("api-version", "3")])) == ("orders-v1", "/orders/8", ["3"])
    assert log_line(versioned, "/orders/8")["route_id"] == "orders-default"


def test_repeated_selector_lines_match_when_any_value_is_equal_and_all_are_removed(versioned):
    r = call(versioned, "/orders/9", [("api-version", "1"), ("api-version", "2")])
    assert received(r) == ("orders-v2", "/orders/9", [])
    assert log_line(versioned, "/orders/9")["route_id"] == "orders-v2-header"


def test_an_encoded_slash_never_becomes_a_path_separator(versioned):
    r = call(versioned, "/v1%2Forders/7")
    assert r.status_code == 404
    assert r.json()["code"] == "no_route"
    assert call(versioned, "/v1%2forders/7").status_code == 404


def test_the_rewritten_path_is_not_routed_again(versioned):
    # `/v1/orders/x` is rewritten to `/orders/x`, which `orders-default` would
    # also match: the request stays with `orders-v1` and its backend.
    r = call(versioned, "/v1/orders/x", [("api-version", "2")])
    assert received(r)[0] == "orders-v1"
    # The header was not stripped: `orders-v1` has no header modifier.
    assert received(r)[2] == ["2"]
    line = log_line(versioned, "/v1/orders/x")
    assert (line["route_id"], line["backend_id"]) == ("orders-v1", "orders-v1")
