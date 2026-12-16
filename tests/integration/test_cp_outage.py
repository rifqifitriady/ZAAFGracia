"""C3 plan checkbox 2 (spec §16.2): a control-plane outage, routes and credentials separately. A
node with no staleness limit keeps serving; a node whose revision has a limit turns stale exactly
when the limit passes after its last control-plane message (crafted cache timestamps stand in for
a 30-minute wait; the real-time run is `test_cp_outage_30min.py`, nightly). JWKS freshness and
the node identity keep their own rules."""

from __future__ import annotations

import copy
import datetime as dt
import json
import signal
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import managed_cache
from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import pb
from fake_node import GATEWAYD_CAPABILITIES, FakeNode, hello
from jwks_server import AUDIENCE, ISSUER, JwksServer, SigningKey
from pgcluster import PgServer, postgres_17
from managed_cache import Plane, accepts, apply, nodes, plane, served_and_cached
from pki import TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure", "nodes", "plane"]  # fixtures

ACK, NACK = pb.APPLY_STATUS_ACK, pb.APPLY_STATUS_NACK
LIMIT = 1800
HOST = {"host": "api.localhost"}


def get(port: int, path: str = "/api/x", token: str | None = None) -> httpx.Response:
    headers = dict(HOST)
    if token:
        headers["authorization"] = f"Bearer {token}"
    return httpx.get(f"http://127.0.0.1:{port}{path}", headers=headers, timeout=5)


def assert_config_stale(response: httpx.Response) -> None:
    """The staleness gate's whole answer (spec §10.6, §12): 503, a JSON body of exactly `code` and
    `request_id` (the id also in `x-request-id`), no caching, and nothing from the upstream."""
    assert response.status_code == 503, response.text
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"code", "request_id"}, body
    assert body["code"] == "config_stale"
    assert isinstance(body["request_id"], str) and body["request_id"]
    assert response.headers["x-request-id"] == body["request_id"]
    assert "echo-a" not in response.text


def static_doc(node: ManagedNode, port: int, echo: Any) -> bytes:
    return json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()


def jwt_doc(node: ManagedNode, port: int, echo: Any, jwks: JwksServer) -> bytes:
    """`/api` behind a JWT policy (refresh 1 s, keys usable for 3 s), `/static` without one."""
    doc = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    doc["spec"]["policies"] = [{
        "id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": ISSUER, "audience": AUDIENCE,
        "jwks_url": jwks.url, "refresh_seconds": 1, "max_stale_seconds": 3, "clock_skew_seconds": 5,
    }]
    doc["spec"]["routes"][0]["policy_ids"] = ["jwt"]
    static = copy.deepcopy(doc["spec"]["routes"][0])
    static.update(id="static", policy_ids=[])
    static["matches"][0]["path"]["value"] = "/static"
    doc["spec"]["routes"].append(static)
    return json.dumps(doc).encode()


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


@pytest.fixture
def signing_key() -> SigningKey:
    return SigningKey("k1")


@pytest.fixture
def jwks(ca: TestCa, signing_key: SigningKey) -> Iterator[JwksServer]:
    issued = ca.issue("jwks", ["localhost"])
    server = JwksServer(issued.cert_file, issued.key_file, [signing_key])
    yield server
    server.stop()


# ---- Routes ------------------------------------------------------------------------------------


def test_without_a_limit_the_node_keeps_serving_through_an_outage(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    set_id = cp.create_set("outage")
    cp.register("edge-1", set_id)
    node = ManagedNode(ca, "edge-1", cp.port)
    try:
        port = free_port()
        cp.publish(set_id, document(port, node.socket, [backend("echo-a", echo("echo-a").address)]))
        wait_for(lambda: node.ready()[0] == 200, 30, "ready")
        cp.halt()
        wait_for(lambda: "gatewayd_managed_connected 0" in node.metrics(), 60, "disconnected")
        for _ in range(5):
            assert get(port).status_code == 200
            assert node.ready()[0] == 200
            time.sleep(1)
        staleness = node.managed()["staleness"]
        assert (staleness["max_stale_seconds"], staleness["stale"], staleness["stale_at_ms"]) == (0, False, None)
    finally:
        node.stop()


def set_limit(cp: ControlPlane, set_id: str, limit: int | None) -> None:
    """The set policy's staleness limit (None: no limit); it is stored on the next revision (C3 spec §7.1)."""
    path = f"/deployment-sets/{set_id}/policy"
    policy = cp.call("GET", path).json()
    updated = cp.call(
        "PUT", path, json={"canary_soak_seconds": policy["canary_soak_seconds"], "max_stale_seconds": limit},
        headers={"If-Match": f'"{policy["version"]}"'},
    )
    assert updated.status_code == 200, updated.text


def test_the_real_control_plane_delivers_a_limit_and_its_removal_to_a_running_node(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    """The real Admin API, distributor and gatewayd (no fake control plane): the policy's limit reaches the node
    with the revision and shows in its managed status (seconds), and a later limit-only publish of the same
    document, with the limit removed, takes it away again with no restart."""
    set_id = cp.create_set("limit-delivery")
    cp.register("edge-1", set_id)
    set_limit(cp, set_id, LIMIT)
    node = ManagedNode(ca, "edge-1", cp.port)
    try:
        port = free_port()
        config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
        cp.publish(set_id, config)
        wait_for(lambda: node.ready()[0] == 200, 30, "ready")
        # The client thread sets the limit right after the apply, a moment after the listener serves.
        staleness = wait_for(
            lambda: (s := node.managed()["staleness"])["max_stale_seconds"] == LIMIT and s, 15, "the 1800 s limit")
        assert staleness["stale"] is False and staleness["stale_at_ms"] is not None
        assert staleness["stale_at_ms"] - staleness["last_contact_at_ms"] >= LIMIT * 1000
        assert get(port).status_code == 200
        pid = node.proc.pid
        # The policy alone changes the limit: the document is the same, the new revision carries `null`.
        set_limit(cp, set_id, None)
        generation, _ = cp.publish(set_id, config)
        assert generation == 2
        staleness = wait_for(
            lambda: (s := node.managed()["staleness"])["max_stale_seconds"] == 0 and s, 15, "the limit removed")
        assert staleness["stale"] is False and staleness["stale_at_ms"] is None
        assert node.proc.pid == pid and node.proc.poll() is None  # no restart
        assert get(port).status_code == 200
    finally:
        node.stop()


def test_a_limit_counts_from_the_last_contact_across_a_restart(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, static_doc(node, port, echo), max_stale_seconds=LIMIT)
    assert managed_cache.read(node.cache_dir / managed_cache.SNAPSHOT)["max_stale_seconds"] == LIMIT
    node.stop()
    plane.down()
    # The limit runs out 10 s after this persisted contact, whatever the restart costs; measured
    # on the monotonic clock, as the node does, so a wall-clock step on the host cannot skew it.
    deadline = time.monotonic() + 10
    managed_cache.set_contact(node.cache_dir, LIMIT - 10)
    node.start()
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    assert get(port).status_code == 200
    wait_for(lambda: get(port).status_code == 503, 25, "503 config_stale")
    # The gate closes at the limit itself (10 s after the crafted contact) and the answer is seen
    # within the spec's 10-15 s window (§16.2): at most 5 s past the deadline.
    late = time.monotonic() - deadline
    print(f"config_stale seen {late:+.2f} s after the deadline")  # shown by -s / -rP
    assert -1 <= late <= 5, f"config_stale seen {late:+.2f} s after the deadline"
    assert_config_stale(get(port))
    assert node.ready() == (503, {"ready": False, "reasons": ["snapshot_stale"]})
    # The monitor thread logs the transition on its next 1 s tick.
    wait_for(lambda: node.events("config_stale"), 3, "the config_stale event")
    assert node.events("config_stale")[-1]["max_stale_seconds"] == LIMIT
    assert "gatewayd_managed_stale 1" in node.metrics()
    fake = plane.up()
    wait_for(lambda: node.ready()[0] == 200, 70, "fresh within the reconnect backoff bound")
    assert get(port).status_code == 200
    wait_for(lambda: node.events("config_fresh"), 3, "the config_fresh event")
    assert fake.hello().active_revision.generation == 3


def test_a_stale_node_refuses_ip_access_and_cors_preflights_with_config_stale(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    """E1 spec §7 row 1a: the staleness gate sits right after client IP resolution, before route
    match, `ip_access` and the CORS preflight answer. While fresh, the node answers 403 `ip_denied`,
    a 204 preflight and a 404; once stale every one of them is 503 `config_stale`, with no CORS
    headers on it."""
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["spec"]["policies"] = [
        {"id": "lan", "kind": "ip_access", "allow": ["192.0.2.0/24"]},
        {"id": "web", "kind": "cors", "allow_origins": ["https://app.example.com"], "allow_methods": ["GET", "PUT"]},
    ]
    config["spec"]["routes"][0]["policy_ids"] = ["lan"]
    cors_route = copy.deepcopy(config["spec"]["routes"][0])
    cors_route.update(id="web", policy_ids=["web"])
    cors_route["matches"][0]["path"]["value"] = "/web"
    config["spec"]["routes"].append(cors_route)
    served_and_cached(node, plane, json.dumps(config).encode(), max_stale_seconds=LIMIT)
    node.stop()
    plane.down()
    managed_cache.set_contact(node.cache_dir, LIMIT - 10)
    node.start()
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    preflight = {
        "host": "api.localhost", "origin": "https://app.example.com", "access-control-request-method": "PUT",
    }

    def probe() -> dict[str, httpx.Response]:
        base = f"http://127.0.0.1:{port}"
        return {
            "ip_denied": httpx.get(f"{base}/api/x", headers=HOST, timeout=5),
            "preflight": httpx.options(f"{base}/web/x", headers=preflight, timeout=5),
            "no_route": httpx.get(f"{base}/nothing", headers=HOST, timeout=5),
        }

    fresh = probe()
    assert (fresh["ip_denied"].status_code, fresh["ip_denied"].json()["code"]) == (403, "ip_denied")
    assert fresh["preflight"].status_code == 204
    assert fresh["preflight"].headers["access-control-allow-origin"] == "https://app.example.com"
    assert (fresh["no_route"].status_code, fresh["no_route"].json()["code"]) == (404, "no_route")
    wait_for(lambda: get(port).status_code == 503, 25, "503 config_stale")
    for name, response in probe().items():
        assert_config_stale(response)
        assert not [h for h in response.headers if h.startswith("access-control-")], (name, dict(response.headers))
    line = [e for e in node.lines() if e.get("path") == "/api/x" and e.get("status") == 503]
    assert line and line[-1]["error"] == "config_stale" and line[-1]["client_ip"] == "127.0.0.1", line


def test_a_cache_past_its_limit_does_not_serve_but_still_fences(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    data = static_doc(node, port, echo)
    served_and_cached(node, plane, data, generation=5, max_stale_seconds=LIMIT)
    node.stop()
    plane.down()
    managed_cache.set_contact(node.cache_dir, LIMIT + 1)
    node.start()
    wait_for(lambda: node.managed().get("cache", {}).get("last_load"), 10, "the cache load")
    load = node.managed()["cache"]["last_load"]
    assert (load["result"], load["reason"]) == ("intact", "stale")
    time.sleep(4)
    assert not accepts(port)
    fake = plane.up()
    fake.hello()
    result = apply(fake, data, 4, max_stale_seconds=LIMIT)
    assert (result.status, result.errors[0].code) == (NACK, "GENERATION_STALE")


# ---- Credentials -------------------------------------------------------------------------------


def jwt_node(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, jwks: JwksServer
) -> tuple[ManagedNode, int]:
    node = ManagedNode(ca, "edge-1", plane.port, env={"SSL_CERT_FILE": str(ca.ca_file)})
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, jwt_doc(node, port, echo, jwks))
    return node, port


def test_jwks_keeps_refreshing_from_the_idp_while_the_control_plane_is_down(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, jwks: JwksServer, signing_key: SigningKey
) -> None:
    node, port = jwt_node(ca, plane, nodes, echo, jwks)
    token = signing_key.token()
    wait_for(lambda: get(port, token=token).status_code == 200, 10, "the first JWKS fetch")
    plane.down()
    fetches = jwks.fetches
    # Twice the 3 s limit of the keys, with the identity provider asked all along.
    waited = time.monotonic()
    wait_for(lambda: time.monotonic() - waited >= 6 and jwks.fetches > fetches, 30, "JWKS refreshes past the key limit")
    assert get(port, token=token).status_code == 200


def test_a_jwks_outage_fails_jwt_routes_closed_while_static_routes_serve(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, jwks: JwksServer, signing_key: SigningKey
) -> None:
    node, port = jwt_node(ca, plane, nodes, echo, jwks)
    token = signing_key.token()
    wait_for(lambda: get(port, token=token).status_code == 200, 10, "the first JWKS fetch")
    jwks.stop()
    wait_for(lambda: get(port, token=token).status_code == 503, 10, "jwks_unavailable")
    assert get(port, token=token).json()["code"] == "jwks_unavailable"
    assert get(port, "/static/x").status_code == 200
    assert node.ready()[0] == 200


def test_both_outages_at_once_keep_their_own_rules(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, jwks: JwksServer, signing_key: SigningKey
) -> None:
    node, port = jwt_node(ca, plane, nodes, echo, jwks)
    token = signing_key.token()
    wait_for(lambda: get(port, token=token).status_code == 200, 10, "the first JWKS fetch")
    plane.down()
    jwks.stop()
    wait_for(lambda: get(port, token=token).status_code == 503, 10, "jwks_unavailable")
    assert get(port, "/static/x").status_code == 200
    assert node.managed()["staleness"]["stale"] is False


def test_an_identity_expiring_during_the_outage_does_not_stop_traffic(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    short_until = now + dt.timedelta(seconds=20)
    short = ca.issue_client("short", ["zaaf://node/edge-1"], not_before=now - dt.timedelta(minutes=1), not_after=short_until)
    node = ManagedNode(ca, "edge-1", plane.port, issued=short)
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, static_doc(node, port, echo))
    plane.down()
    expired = short_until + dt.timedelta(seconds=1)
    wait_for(lambda: dt.datetime.now(dt.timezone.utc) > expired, 30, "the identity certificate to expire")
    assert get(port).status_code == 200
    node.install(ca.issue_client("renewed", ["zaaf://node/edge-1"]))
    fake = plane.up()
    node.signal(signal.SIGHUP)
    assert fake.hello(timeout=30).node_id == "edge-1"
    wait_for(lambda: node.managed()["control_plane"]["connected"], 30, "reconnected")
    assert get(port).status_code == 200


def test_a_node_without_managed_staleness_is_incompatible_for_a_limit(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    """Spec §16.2: a C2 node (no `managed_staleness`) would ignore the limit, so the control plane
    shows it `incompatible` and sends it nothing."""
    set_id = cp.create_set("limited")
    policy = cp.call("GET", f"/deployment-sets/{set_id}/policy").json()
    updated = cp.call(
        "PUT", f"/deployment-sets/{set_id}/policy",
        json={"canary_soak_seconds": policy["canary_soak_seconds"], "max_stale_seconds": LIMIT},
        headers={"If-Match": f'"{policy["version"]}"'},
    )
    assert updated.status_code == 200, updated.text
    cp.register("edge-1", set_id)
    c2 = tuple(name for name in GATEWAYD_CAPABILITIES if name != "managed_staleness")
    cert = ca.issue_client(f"edge-1-{time.monotonic_ns()}", ["zaaf://node/edge-1"])
    fake = FakeNode(cp.port, ca.ca_file, cert.cert_file, cert.key_file, hello("edge-1", capabilities=c2))
    try:
        wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 1, 15, "the C2 node connected")
        cp.publish(set_id, document(free_port(), "/run/gateway/admin.sock", [backend("echo-a", echo("echo-a").address)]))
        fake.no_snapshot(3.0)
        node = cp.node(set_id, "edge-1")
        assert (node["compatibility"], node["missing_capabilities"]) == ("incompatible", ["managed_staleness"])
    finally:
        fake.close()
