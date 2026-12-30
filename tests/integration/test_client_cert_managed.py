"""End to end: a real `gatewayd --managed` maps client certificates to consumers through a key set of kind
`client_cert` that it receives from the real control plane (E2 spec 8.3, 5 and 10). A certificate registered
through the Admin API opens a route with no new revision, a revoked certificate or key is refused on a live
keep-alive connection, and the audit trail names a certificate by its id, never by its value. Functional bounds
only: the revocation latency is measured and printed (run with `-s`), not promised."""

from __future__ import annotations

import json
import re
import ssl
import statistics
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from pgcluster import PgServer, postgres_17
from pki import Issued, TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure"]  # fixture

BOUND_SECONDS = 15  # a functional bound for a change to reach a node, not a measurement
HOST = {"host": "api.localhost"}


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
def start_node(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., ManagedNode]]:
    started: list[ManagedNode] = []

    def start(node_id: str = "edge-1") -> ManagedNode:
        node = ManagedNode(ca, node_id, cp.port)
        started.append(node)
        return node

    yield start
    for node in started:
        node.stop()


@dataclass
class Pki:
    """The listener's own CA and certificate, and the CA of the callers' certificates."""

    server_ca: TestCa
    server: Issued
    clients: TestCa


@pytest.fixture
def pki(tmp_path: Path) -> Pki:
    server_ca = TestCa(tmp_path, "server test CA")
    return Pki(server_ca, server_ca.issue("gateway", ["api.localhost", "127.0.0.1"]), TestCa(tmp_path, "client test CA"))


def expiry(days: int = 30) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


def not_after(issued: Issued) -> str:
    return issued.certificate.not_valid_after_utc.isoformat()


class Certs:
    """The key set `partners` of kind `client_cert` in one deployment set, and the calls that fill it."""

    def __init__(self, cp: ControlPlane, name: str = "payments", node_id: str = "edge-1") -> None:
        self.cp = cp
        self.set_id = cp.create_set(name)
        cp.register(node_id, self.set_id)
        self.base = f"/deployment-sets/{self.set_id}/key-sets"
        response = cp.call("POST", self.base, json={"id": "partners", "kind": "client_cert"})
        assert response.status_code == 201, response.text
        self.keys = f"{self.base}/partners"

    def consumer(self, consumer_id: str, scopes: list[str]) -> None:
        response = self.cp.call("POST", f"{self.keys}/consumers", json={"id": consumer_id, "scopes": scopes})
        assert response.status_code == 201, response.text

    def register(self, consumer_id: str, match_kind: str, match_value: str) -> dict[str, Any]:
        body = {"consumer": consumer_id, "match_kind": match_kind, "match_value": match_value, "expires_at": expiry()}
        response = self.cp.call("POST", f"{self.keys}/cert-credentials", json=body)
        assert response.status_code == 201, response.text
        return response.json()

    def unregister(self, credential_id: str) -> None:
        response = self.cp.call("POST", f"{self.keys}/cert-credentials/{credential_id}/revoke")
        assert response.status_code == 200, response.text

    def revoke(self, kind: str, value: str, until: str) -> dict[str, Any]:
        response = self.cp.call("POST", f"{self.keys}/cert-revocations", json={"kind": kind, "value": value, "until": until})
        assert response.status_code in (200, 201), response.text
        return response.json()


def cert_document(node: ManagedNode, port: int, echo: Any, pki: Pki, *, max_stale_seconds: int = 600) -> dict[str, Any]:
    """An HTTPS listener that asks for client certificates; `/api` needs a certificate the key set maps to a
    consumer with the scope `orders:read`, `/open` binds no policy."""
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["metadata"]["name"] = "certs"
    spec = config["spec"]
    listener = spec["listeners"][0]
    listener.update(protocol="HTTPS", tls={"certificate_file": str(pki.server.cert_file), "private_key_file": str(pki.server.key_file)})
    listener["client_auth"] = {"mode": "optional", "ca_file": str(pki.clients.ca_file)}
    spec["credential_sets"] = [{"id": "partners", "kind": "client_cert", "max_stale_seconds": max_stale_seconds}]
    spec["policies"] = [
        {"id": "mtls", "kind": "client_cert", "credential_set": "partners", "identity": {"forward": True}},
        {"id": "orders-read", "kind": "authorization", "require": {"scopes_any": ["orders:read"]}},
    ]
    spec["routes"][0]["policy_ids"] = ["mtls", "orders-read"]
    open_route = json.loads(json.dumps(spec["routes"][0]))
    open_route.update(id="open", policy_ids=[])
    open_route["matches"][0]["path"]["value"] = "/open"
    spec["routes"].append(open_route)
    return config


def tls_client(pki: Pki, issued: Issued | None = None) -> httpx.Client:
    context = ssl.create_default_context(cafile=str(pki.server_ca.ca_file))
    if issued is not None:
        context.load_cert_chain(str(issued.cert_file), str(issued.key_file))
    return httpx.Client(verify=context, timeout=10)


def get(port: int, pki: Pki, issued: Issued | None = None, path: str = "/api/orders") -> httpx.Response:
    """One request on a connection of its own."""
    with tls_client(pki, issued) as client:
        return client.get(f"https://127.0.0.1:{port}{path}", headers=HOST)


def code(port: int, pki: Pki, issued: Issued | None = None) -> int:
    """The status a request gets, or 0 while the listener is not up yet."""
    try:
        return get(port, pki, issued).status_code
    except (httpx.TransportError, ssl.SSLError, OSError):
        return 0


def local_port(response: httpx.Response) -> int:
    """The client's port of the connection a response came on: equal ports are one connection."""
    return int(response.extensions["network_stream"].get_extra_info("socket").getsockname()[1])


def converged(cp: ControlPlane, set_id: str) -> bool:
    item = cp.node(set_id, "edge-1")
    return bool(item["converged"]) and any(c["result"] == "ack" for c in item["credentials"])


def access_lines(node: ManagedNode) -> list[dict[str, Any]]:
    return [line for line in node.lines() if "request_id" in line]


def reason_of(node: ManagedNode, refused: httpx.Response) -> str | None:
    """`auth_reason` in the access-log line of this very response, found by the request id of its body (the line is
    written after the response, so it is waited for)."""
    request_id = refused.json()["request_id"]
    line = wait_for(
        lambda: next((entry for entry in access_lines(node) if entry.get("request_id") == request_id), None), 10, "the access-log line of the refusal"
    )
    return line.get("auth_reason")


def running(cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki, *, max_stale_seconds: int = 600) -> tuple[Certs, ManagedNode, int]:
    """A deployment set with the key set and its consumer `acme`, and a node serving the published document."""
    certs = Certs(cp)
    certs.consumer("acme", ["orders:read"])
    node, port = start_node(), free_port()
    cp.publish(certs.set_id, cert_document(node, port, echo, pki, max_stale_seconds=max_stale_seconds))
    return certs, node, port


def admitted(port: int, pki: Pki, issued: Issued, what: str = "the certificate to be admitted") -> None:
    wait_for(lambda: code(port, pki, issued) == 200, BOUND_SECONDS, what)


def test_a_registered_certificate_is_admitted_with_its_consumer(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    certs, node, port = running(cp, start_node, echo, pki)
    partner = pki.clients.issue_client("partner", ["spiffe://acme/orders"])
    certs.register("acme", "san_uri", "spiffe://acme/orders")
    admitted(port, pki, partner)

    response = get(port, pki, partner)
    assert response.status_code == 200
    seen = dict(response.json()["headers"])
    assert seen["x-zaaf-auth-method"] == "client_cert"
    assert seen["x-zaaf-auth-consumer"] == "client_cert:acme"
    assert seen["x-zaaf-auth-scopes"] == "orders:read"
    # A route that binds no policy serves a caller with no certificate at all.
    assert get(port, pki, None, "/open/page").status_code == 200
    assert 'method="client_cert",outcome="ok"' in node.metrics()
    request_id = response.headers["x-request-id"]
    line = wait_for(
        lambda: next((entry for entry in access_lines(node) if entry.get("request_id") == request_id), None), 10, "the access-log line of the admitted request"
    )
    assert (line["status"], line["auth_method"], line["consumer_id"]) == (200, "client_cert", "client_cert:acme")


def test_an_unregistered_certificate_is_401_unmapped(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    certs, node, port = running(cp, start_node, echo, pki)
    known = pki.clients.issue_client("known", ["spiffe://acme/known"])
    stranger = pki.clients.issue_client("stranger", ["spiffe://acme/stranger"])
    certs.register("acme", "san_uri", "spiffe://acme/known")
    admitted(port, pki, known)

    refused = get(port, pki, stranger)
    assert refused.status_code == 401 and refused.json()["code"] == "unauthorized"
    assert "www-authenticate" not in refused.headers
    assert reason_of(node, refused) == "unmapped"
    # A certificate the listener's CA does not vouch for never reaches the route.
    foreign = TestCa(pki.clients.directory, "foreign test CA").issue_client("foreign", ["spiffe://acme/known"])
    with pytest.raises((httpx.TransportError, ssl.SSLError, OSError)):
        get(port, pki, foreign)


def test_a_registration_applies_without_a_new_revision(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    certs, node, port = running(cp, start_node, echo, pki)
    first = pki.clients.issue_client("first", ["spiffe://acme/first"])
    later = pki.clients.issue_client("later", ["spiffe://acme/later"])
    certs.register("acme", "san_uri", "spiffe://acme/first")
    admitted(port, pki, first)
    wait_for(lambda: converged(cp, certs.set_id), BOUND_SECONDS, "the node's answer for the key set")
    assert get(port, pki, later).status_code == 401

    applied, generation = len(node.applied()), cp.call("GET", f"/deployment-sets/{certs.set_id}").json()["generation"]
    managed_before = node.managed()
    certs.register("acme", "san_uri", "spiffe://acme/later")
    admitted(port, pki, later, "the later certificate to be admitted")
    assert len(node.applied()) == applied, "a registration is not a configuration revision"
    assert cp.call("GET", f"/deployment-sets/{certs.set_id}").json()["generation"] == generation
    assert node.managed()["active"] == managed_before["active"], "the node runs the same snapshot and generation"
    assert node.proc.poll() is None and len(node.events("managed_started")) == 1, "the node restarted"


def test_a_revoked_fingerprint_is_refused_on_a_live_keepalive_connection(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    certs, node, port = running(cp, start_node, echo, pki)
    partner = pki.clients.issue_client("partner", ["spiffe://acme/orders"])
    other = pki.clients.issue_client("other", ["spiffe://acme/orders"])  # the same name, another key
    certs.register("acme", "san_uri", "spiffe://acme/orders")
    admitted(port, pki, partner)
    admitted(port, pki, other)

    with tls_client(pki, partner) as live:
        url = f"https://127.0.0.1:{port}/api/orders"
        ports = {local_port(r) for r in (live.get(url, headers=HOST) for _ in range(3)) if r.status_code == 200}
        assert len(ports) == 1, "the requests did not share a connection"
        certs.revoke("cert_sha256", partner.cert_sha256, not_after(partner))
        answers: list[tuple[httpx.Response, int]] = []

        def poll() -> bool:
            with live.stream("GET", url, headers=HOST) as response:
                connection = local_port(response)  # before the body is read: a refusal ends the connection
                response.read()
            answers.append((response, connection))
            return response.status_code == 401

        wait_for(poll, BOUND_SECONDS, "the revoked fingerprint to be refused")
        refused, refused_port = answers[-1]
        assert refused.json()["code"] == "unauthorized"
        assert refused_port in ports, "the refusal came on the connection that was open before the revocation"
    assert reason_of(node, refused) == "revoked"
    assert code(port, pki, partner) == 401
    assert code(port, pki, other) == 200, "only the revoked certificate is refused, not another one of the same name"


def test_a_revoked_key_hash_refuses_a_reissued_certificate(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    certs, node, port = running(cp, start_node, echo, pki)
    original = pki.clients.issue_client("original", ["spiffe://acme/orders"])
    renewed = pki.clients.issue_client("renewed", ["spiffe://acme/orders"], same_key_as=original)
    replaced = pki.clients.issue_client("replaced", ["spiffe://acme/orders"])  # a new key under the same name
    assert renewed.spki_sha256 == original.spki_sha256 != replaced.spki_sha256
    certs.register("acme", "san_uri", "spiffe://acme/orders")
    for issued in (original, renewed, replaced):
        admitted(port, pki, issued)

    # The operator chooses `until` for a key: after it no certificate of that key can still be valid.
    certs.revoke("spki_sha256", original.spki_sha256, expiry(2))
    wait_for(lambda: code(port, pki, original) == 401, BOUND_SECONDS, "the revoked key to be refused")
    reissued = get(port, pki, renewed)
    assert reissued.status_code == 401, "a certificate issued later for the same key is refused too"
    assert reason_of(node, reissued) == "revoked"
    assert code(port, pki, replaced) == 200, "a new key for the same name is not affected"


def test_two_registrations_of_different_consumers_are_ambiguous(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    certs, node, port = running(cp, start_node, echo, pki)
    certs.consumer("other", ["orders:read"])
    both = pki.clients.issue_client("both", ["spiffe://acme/orders"], dns=["orders.acme.test"])
    certs.register("acme", "san_uri", "spiffe://acme/orders")
    wait_for(lambda: code(port, pki, both) == 200, BOUND_SECONDS, "the first registration to be applied")
    certs.register("other", "san_dns", "orders.acme.test")
    wait_for(lambda: code(port, pki, both) == 401, BOUND_SECONDS, "the second registration to make the certificate ambiguous")
    ambiguous = get(port, pki, both)
    assert ambiguous.status_code == 401 and reason_of(node, ambiguous) == "ambiguous"


def test_rotation_with_overlap(cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki) -> None:
    certs, node, port = running(cp, start_node, echo, pki)
    old = pki.clients.issue_client("old", ["spiffe://acme/orders"])
    new = pki.clients.issue_client("new", ["spiffe://acme/orders-next"])
    old_entry = certs.register("acme", "san_uri", "spiffe://acme/orders")
    certs.register("acme", "san_uri", "spiffe://acme/orders-next")
    admitted(port, pki, old, "the old certificate to be admitted")
    admitted(port, pki, new, "the new certificate to be admitted")
    assert dict(get(port, pki, new).json()["headers"])["x-zaaf-auth-consumer"] == "client_cert:acme"

    certs.unregister(old_entry["id"])
    wait_for(lambda: code(port, pki, old) == 401, BOUND_SECONDS, "the old certificate to be refused")
    removed = get(port, pki, old)
    assert removed.status_code == 401 and reason_of(node, removed) == "unmapped"
    assert code(port, pki, new) == 200


def test_a_node_restarted_with_the_control_plane_down_answers_503_credentials_unavailable(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    """The entries of a key set are memory only: the node keeps no copy of them on its disk (only the fence of
    `credentials.v1`, which holds no entry), so after a restart it knows nobody until the control plane sends the set."""
    certs, node, port = running(cp, start_node, echo, pki)
    partner = pki.clients.issue_client("partner", ["spiffe://acme/orders"])
    certs.register("acme", "san_uri", "spiffe://acme/orders")
    admitted(port, pki, partner)
    wait_for(lambda: converged(cp, certs.set_id), BOUND_SECONDS, "the node's answer for the key set")

    cp.halt()
    node.restart()
    wait_for(lambda: code(port, pki, partner) == 503, 30, "the restarted node to serve from its cache")
    refused = get(port, pki, partner)
    assert refused.json()["code"] == "credentials_unavailable"
    nobody = get(port, pki)
    assert nobody.status_code == 503 and nobody.json()["code"] == "credentials_unavailable", "a route that needs the set cannot say who is unknown"
    assert get(port, pki, None, "/open/page").status_code == 200, "a route that binds no key set still serves"
    fence_file = node.cache_dir / "credentials.v1"
    assert fence_file.exists(), "the fence of the key set was never written"
    stored = fence_file.read_text()
    assert "spiffe://" not in stored and "orders" not in stored, "an entry of the key set reached the disk"

    cp.start_distributor()
    cp.start_api()
    wait_for(lambda: code(port, pki, partner) == 200, 60, "the node to receive its set once the control plane is back")


def test_a_revoked_fingerprint_is_written_to_the_fence_and_stays_refused_after_a_restart(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    certs, node, port = running(cp, start_node, echo, pki)
    revoked = pki.clients.issue_client("revoked", ["spiffe://acme/orders"])
    kept = pki.clients.issue_client("kept", ["spiffe://acme/kept"])
    certs.register("acme", "san_uri", "spiffe://acme/orders")
    certs.register("acme", "san_uri", "spiffe://acme/kept")
    admitted(port, pki, revoked)
    admitted(port, pki, kept)
    certs.revoke("cert_sha256", revoked.cert_sha256, not_after(revoked))
    wait_for(lambda: code(port, pki, revoked) == 401, BOUND_SECONDS, "the revoked fingerprint to be refused")
    wait_for(lambda: converged(cp, certs.set_id), BOUND_SECONDS, "the node's answer for the key set")

    fence_file = node.cache_dir / "credentials.v1"
    fence = fence_file.read_text()
    assert f"cert:{revoked.cert_sha256}" in fence, "the revoked fingerprint is not in the fence"
    assert "spiffe://" not in fence and kept.cert_sha256 not in fence

    cp.halt()
    node.restart()
    wait_for(lambda: code(port, pki, kept) == 503, 30, "the restarted node to serve from its cache")
    assert get(port, pki, revoked).json()["code"] == "credentials_unavailable", "with no set the node cannot tell, so it refuses with 503"
    # The restart kept the file. That the node reads the fence back and refuses the hash with the control plane's set
    # no longer listing it is the Rust test of the fence round trip; here the control plane resends the revocation.
    assert f"cert:{revoked.cert_sha256}" in fence_file.read_text(), "the restart dropped the revoked fingerprint from the fence"
    cp.start_distributor()
    cp.start_api()
    wait_for(lambda: code(port, pki, kept) == 200, 60, "the node to receive its set once the control plane is back")
    refused_again = get(port, pki, revoked)
    assert refused_again.status_code == 401 and reason_of(node, refused_again) == "revoked"


def test_a_stale_set_answers_503_credentials_stale(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    # Waits for the shortest staleness limit (120 s) to pass after the control plane went away: no way to shorten it.
    certs, node, port = running(cp, start_node, echo, pki, max_stale_seconds=120)
    partner = pki.clients.issue_client("partner", ["spiffe://acme/orders"])
    certs.register("acme", "san_uri", "spiffe://acme/orders")
    admitted(port, pki, partner)
    wait_for(lambda: converged(cp, certs.set_id), BOUND_SECONDS, "the node's answer for the key set")

    cp.halt()
    wait_for(lambda: code(port, pki, partner) == 503, 180, "the key set to go stale")
    assert get(port, pki, partner).json()["code"] == "credentials_stale"
    nobody = get(port, pki)
    assert nobody.status_code == 503 and nobody.json()["code"] == "credentials_stale", "a route that needs the set cannot say who is unknown"
    assert get(port, pki, None, "/open/page").status_code == 200

    cp.start_distributor()
    cp.start_api()
    wait_for(lambda: code(port, pki, partner) == 200, 60, "the node to be current again once the control plane is back")


def test_the_audit_log_names_the_certificate_by_its_id_not_its_value(cp: ControlPlane, pki: Pki) -> None:
    certs = Certs(cp)
    certs.consumer("acme", ["orders:read"])
    partner = pki.clients.issue_client("partner", ["spiffe://acme/orders"], dns=["orders.acme.test"])
    by_uri = certs.register("acme", "san_uri", "spiffe://acme/orders")
    certs.register("acme", "san_dns", "orders.acme.test")
    by_key = certs.register("acme", "spki_sha256", partner.spki_sha256)
    certs.unregister(by_uri["id"])
    certs.revoke("cert_sha256", partner.cert_sha256, not_after(partner))
    certs.revoke("spki_sha256", partner.spki_sha256, expiry(2))

    response = cp.call("GET", "/audit", params={"set_id": certs.set_id, "limit": 200})
    assert response.status_code == 200, response.text
    items = [item for item in response.json()["items"] if item["action"].startswith("cert_")]
    actions = sorted(item["action"] for item in items)
    assert actions == ["cert_credential.create"] * 3 + ["cert_credential.revoke"] + ["cert_revocation.create"] * 2, actions
    text = json.dumps(items)
    for value in ("spiffe://acme/orders", "orders.acme.test", partner.spki_sha256, partner.cert_sha256):
        assert value not in text, f"the audit trail holds a value of a certificate: {value[:20]}"
    ids = {item["details"].get("credential_id") for item in items}
    assert by_uri["id"] in ids and by_key["id"] in ids, "the entries are named by their ids"
    prefixes = {item["details"].get("hash_prefix") for item in items}
    assert partner.spki_sha256[:16] in prefixes and partner.cert_sha256[:16] in prefixes
    assert not any(re.fullmatch(r"[0-9a-f]{64}", str(v)) for item in items for v in item["details"].values())


LATENCY_RUNS = 20
SPEC_BOUND_SECONDS = 10  # spec 5.3: p99 at most 3 s with notifications healthy, at most 10 s when they are lost
HEALTHY_MEDIAN_SECONDS = 3


def test_a_revocation_reaches_the_node_within_the_bound(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any, pki: Pki
) -> None:
    """Revoke, then ask on the same keep-alive connection every 100 ms until the first 401. The time from the answer
    of the revoke endpoint to that 401 is recorded and printed (run with `-s`). It is a functional check on one node
    and one machine, not a benchmark: the asserted bound is the 10 s of spec 5.3 for every run and the 3 s of the
    healthy case for the median, so a slow machine does not fail a correct build."""
    certs, node, port = running(cp, start_node, echo, pki)
    url = f"https://127.0.0.1:{port}/api/orders"
    elapsed: list[float] = []
    for n in range(LATENCY_RUNS):
        leaf = pki.clients.issue_client(f"latency-{n}", [f"spiffe://acme/latency/{n}"])
        certs.consumer(f"latency-{n}", ["orders:read"])  # a consumer holds at most 10 active registrations
        certs.register(f"latency-{n}", "san_uri", f"spiffe://acme/latency/{n}")
        admitted(port, pki, leaf)
        with tls_client(pki, leaf) as live:
            with live.stream("GET", url, headers=HOST) as first:
                opened = local_port(first)
                first.read()
            assert first.status_code == 200
            certs.revoke("cert_sha256", leaf.cert_sha256, not_after(leaf))
            started = time.monotonic()
            while True:
                with live.stream("GET", url, headers=HOST) as response:
                    connection = local_port(response)
                    response.read()
                if response.status_code == 401:
                    break
                assert response.status_code == 200, response.status_code
                assert time.monotonic() - started < SPEC_BOUND_SECONDS * 2, "the revocation did not reach the node"
                time.sleep(0.1)
            elapsed.append(time.monotonic() - started)
            assert connection == opened, "the refusal came on the connection that was open before the revocation"
            assert reason_of(node, response) == "revoked"
    ordered = sorted(elapsed)
    print(
        f"\nrevocation latency over {LATENCY_RUNS} runs (revoke answered to first 401, 100 ms polling): "
        f"min {ordered[0]:.2f} s, median {statistics.median(ordered):.2f} s, max {ordered[-1]:.2f} s; all: "
        + ", ".join(f"{x:.2f}" for x in elapsed)
    )
    assert ordered[-1] <= SPEC_BOUND_SECONDS, ordered
    assert statistics.median(ordered) <= HEALTHY_MEDIAN_SECONDS, ordered
