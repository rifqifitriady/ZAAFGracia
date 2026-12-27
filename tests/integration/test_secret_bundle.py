"""E2a end to end: a real `gatewayd --managed` takes listener certificates from the secret bundle (E2 spec
9.3 to 9.7). Against the real Admin API and distributor: the certificate is served, a new version
replaces it without a restart, a revoked version holds the node back, and no private key reaches a
cache, a log, a status or an audit row. Against the fake control plane: what the node checks in a bundle."""

from __future__ import annotations

import json
import socket
import ssl
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from cryptography import x509

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import material
from managed_cache import Plane, apply, nodes, plane
from pgcluster import PgServer, postgres_17
from pki import Issued, TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure", "nodes", "plane"]  # fixtures

ACK = 1  # pb.APPLY_STATUS_ACK
CANARY = "zcanary-secret-e2a-client"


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


def refs_document(node: ManagedNode, port: int, echo: Any, name: str = "refs") -> dict[str, Any]:
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["metadata"]["name"] = name
    config["spec"]["listeners"][0].update(
        protocol="HTTPS", http2=True, tls={"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}
    )
    return config


def store(cp: ControlPlane, set_id: str, issued: Issued, *, first: bool) -> None:
    """The listener's certificate and key as secrets: new secrets, or a new version of both."""
    for secret_id, kind, path in (("edge-cert", "tls_certificate", issued.cert_file), ("edge-key", "tls_private_key", issued.key_file)):
        body = {"media_type": "application/x-pem-file", "value": path.read_text()}
        if first:
            response = cp.call("POST", f"/deployment-sets/{set_id}/secrets", json={"id": secret_id, "kind": kind, **body})
        else:
            response = cp.call("POST", f"/deployment-sets/{set_id}/secrets/{secret_id}/versions", json=body)
        assert response.status_code == 201, response.text


def served_serial(port: int, ca: TestCa, *, tls12: bool = False) -> int:
    """The serial of the certificate a fresh TLS connection to `port` is given (a new full handshake);
    `tls12` limits the client to TLS 1.2."""
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    if tls12:
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
        der = tls.getpeercert(binary_form=True)
    assert der is not None
    return x509.load_der_x509_certificate(der).serial_number


def negotiated_protocol(port: int, ca: TestCa) -> str | None:
    """The ALPN protocol a client that offers `h2` and `http/1.1` gets from the listener."""
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    context.set_alpn_protocols(["h2", "http/1.1"])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
        return tls.selected_alpn_protocol()


def serial_of(issued: Issued) -> int:
    return x509.load_pem_x509_certificate(issued.cert_file.read_bytes()).serial_number


def converged(cp: ControlPlane, set_id: str, generation: int) -> bool:
    item = cp.node(set_id, "edge-1")
    return bool(item["converged"]) and item["active"]["generation"] == generation


def enrolled(cp: ControlPlane) -> str:
    set_id = cp.create_set("payments")
    cp.register("edge-1", set_id)
    return set_id


# --- the real control plane and a real node ------------------------------------------------------


def test_a_listener_serves_the_certificate_from_the_bundle_and_a_new_version_replaces_it_without_a_restart(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any
) -> None:
    """Needs the callback-based certificate cell (spike S1, Task 9). With Fallback B the second publish is
    NACKed `RESTART_REQUIRED` (a permanent code: the rollout halts and the distributor does not retry), and
    this test is replaced by the one after it."""
    set_id = enrolled(cp)
    first, second = ca.issue("listener-1", ["127.0.0.1"]), ca.issue("listener-2", ["127.0.0.1"])
    store(cp, set_id, first, first=True)
    node, port = start_node(), free_port()
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: converged(cp, set_id, 1), 20, "the first revision")
    assert served_serial(port, ca) == serial_of(first)
    # The listener built with a certificate callback still speaks h2 and still serves a TLS 1.2 client.
    assert negotiated_protocol(port, ca) == "h2"
    assert served_serial(port, ca, tls12=True) == serial_of(first)
    pid = node.proc.pid

    store(cp, set_id, second, first=False)
    generation, _ = cp.publish(set_id, refs_document(node, port, echo))  # the same document: only the pins changed
    assert generation == 2
    wait_for(lambda: converged(cp, set_id, 2), 20, "the revision that pins the new versions")
    assert served_serial(port, ca) == serial_of(second)
    assert node.proc.poll() is None and node.proc.pid == pid, "the node restarted"
    assert node.status()["managed"]["control_plane"]["connected"] is True


@pytest.mark.skip(reason="replaces the test above only when spike S1 recorded FAIL (Task 9, Fallback B); remove the marker then")
def test_fallback_b_a_new_certificate_needs_a_restart_of_the_node(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any
) -> None:
    set_id = enrolled(cp)
    first, second = ca.issue("listener-1", ["127.0.0.1"]), ca.issue("listener-2", ["127.0.0.1"])
    store(cp, set_id, first, first=True)
    node, port = start_node(), free_port()
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: converged(cp, set_id, 1), 20, "the first revision")
    store(cp, set_id, second, first=False)
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: "RESTART_REQUIRED" in json.dumps(cp.node(set_id, "edge-1")["last_result"]), 20, "the refusal")
    assert served_serial(port, ca) == serial_of(first), "the node keeps serving what it has"
    node.stop()
    node.start()  # a restarted node takes the newest revision as its first snapshot
    wait_for(lambda: converged(cp, set_id, 2), 30, "the restarted node")
    assert served_serial(port, ca) == serial_of(second)


def test_a_node_is_held_back_from_a_revoked_version_until_a_newer_revision_replaces_it(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    set_id = enrolled(cp)
    first, second = ca.issue("listener-1", ["127.0.0.1"]), ca.issue("listener-2", ["127.0.0.1"])
    store(cp, set_id, first, first=True)
    port = free_port()
    node = ManagedNode(ca, "edge-1", cp.port, start=False)
    try:
        cp.publish(set_id, refs_document(node, port, echo))
        revoked = cp.call("POST", f"/deployment-sets/{set_id}/secrets/edge-key/versions/1/revoke")
        assert revoked.status_code == 200, revoked.text
        node.start()
        wait_for(lambda: cp.node(set_id, "edge-1")["held_reason"] == "secret_revoked", 20, "the hold")
        assert node.ready()[0] == 503 and node.status()["generation"] == 0, "nothing was applied"
        held = cp.distributor_events("snapshot_held")
        assert any(e.get("secret_id") == "edge-key" and e.get("secret_version") == 1 for e in held)

        store(cp, set_id, second, first=False)  # version 2 of both
        cp.publish(set_id, refs_document(node, port, echo, name="refs-2"))
        wait_for(lambda: converged(cp, set_id, 2), 20, "the revision that replaces the revoked version")
        assert cp.node(set_id, "edge-1")["held_reason"] is None
        assert served_serial(port, ca) == serial_of(second)
    finally:
        if hasattr(node, "proc"):  # `start=False` leaves no process until `start()`
            node.stop()


def needles(*keys: Path) -> dict[str, bytes]:
    """Every base64 line of each PEM private key body, so a key embedded anywhere (wrapped, escaped) shows."""
    return {
        f"{key.parent.name}/{key.name}:{n}": line
        for key in keys
        for n, line in enumerate(key.read_bytes().splitlines()[1:-1])
        if len(line) >= 32
    }


def found_in(texts: dict[str, bytes], needle_set: dict[str, bytes]) -> set[str]:
    return {f"{where}: {name}" for where, data in texts.items() for name, needle in needle_set.items() if needle in data}


def test_no_private_key_or_secret_reaches_a_cache_a_log_a_status_or_an_audit_row(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any, tmp_path: Path
) -> None:
    set_id = enrolled(cp)
    first, second = ca.issue("listener-1", ["127.0.0.1"]), ca.issue("listener-2", ["127.0.0.1"])
    store(cp, set_id, first, first=True)
    stored = cp.call("POST", f"/deployment-sets/{set_id}/secrets", json={"id": "api-client", "kind": "client_secret", "media_type": "application/octet-stream", "value": CANARY})
    assert stored.status_code == 201, stored.text
    node, port = start_node(), free_port()
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: converged(cp, set_id, 1), 20, "the first revision")
    store(cp, set_id, second, first=False)
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: converged(cp, set_id, 2), 20, "the second revision")
    assert served_serial(port, ca) == serial_of(second)

    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        audit = "\n".join(str(row[0]) for row in conn.execute("SELECT details::text FROM audit_log"))
        ciphertexts = b"".join(bytes(row[0]) for row in conn.execute("SELECT ciphertext FROM secret_versions"))
    texts: dict[str, bytes] = {
        "audit_log": audit.encode(),
        "secret_versions": ciphertexts,
        "api log": (tmp_path / "api.stderr").read_bytes(),
        "distributor log": (tmp_path / "distributor.stderr").read_bytes(),
        "node log": node.log_path.read_bytes(),
        "node status": json.dumps(node.status()).encode(),
        "node metrics": node.metrics().encode(),
        "nodes api": json.dumps(cp.nodes(set_id)).encode(),
        "secrets api": cp.call("GET", f"/deployment-sets/{set_id}/secrets").content,
    }
    for path in node.cache_dir.iterdir():
        if path.is_file():
            texts[f"cache {path.name}"] = path.read_bytes()
    keys = needles(first.key_file, second.key_file)
    assert len(keys) >= 4, "the key files were not read"
    everything = {**keys, "canary": CANARY.encode()}
    assert found_in(texts, everything) == set()
    # The scan can fail: the same search finds a key line and the canary planted in a copy of a log.
    planted = dict(texts)
    planted["planted"] = first.key_file.read_bytes() + second.key_file.read_bytes() + CANARY.encode()
    assert {name.split(": ")[1] for name in found_in({"planted": planted["planted"]}, everything)} == set(everything)


# --- the fake control plane: what the node checks in a bundle ------------------------------------


def test_the_node_checks_references_against_the_bundle_it_was_sent(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    tls = ca.issue("listener", ["127.0.0.1"])
    cert, key = material("edge-cert", tls.cert_file.read_bytes()), material("edge-key", tls.key_file.read_bytes())
    port = free_port()
    data = json.dumps(refs_document(node, port, echo)).encode()
    assert plane().hello().node_id == "edge-1"

    assert apply(plane(), data, 1).errors[0].code == "SECRET_MISSING"
    extra = material("unused", b"fake-unused-value", media_type="application/octet-stream")
    assert apply(plane(), data, 1, secrets=(cert, key, extra)).errors[0].code == "SECRET_UNREFERENCED"
    accepted = apply(plane(), data, 1, secrets=(cert, key))
    assert accepted.status == ACK, accepted
    assert httpx.get(f"https://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5, verify=False).status_code == 200

    # The same id and version with other bytes is a different secret under an old name. The certificate is
    # the one that changes: one more newline keeps it a valid chain for the same key, so no check but the
    # reuse check can refuse the bundle.
    changed = json.dumps(refs_document(node, port, echo, name="refs-2")).encode()
    reused = material("edge-cert", tls.cert_file.read_bytes() + b"\n")
    assert apply(plane(), changed, 2, secrets=(reused, key)).errors[0].code == "SECRET_REUSED"
    assert node.status()["managed"]["active"]["generation"] == 1


def test_the_node_refuses_a_damaged_bundle_before_it_applies_anything(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    tls = ca.issue("listener", ["127.0.0.1"])
    cert, key = material("edge-cert", tls.cert_file.read_bytes()), material("edge-key", tls.key_file.read_bytes())
    data = json.dumps(refs_document(node, free_port(), echo)).encode()
    assert plane().hello().node_id == "edge-1"
    broken = material("edge-key", tls.key_file.read_bytes())
    broken.sha256 = b"\x00" * 32
    assert apply(plane(), data, 1, secrets=(cert, broken)).errors[0].code == "SECRET_DIGEST_MISMATCH"
    assert apply(plane(), data, 1, secrets=(cert, key), secrets_sha256=b"\x01" * 32).errors[0].code == "SECRETS_DIGEST_MISMATCH"
    big = material("big", b"x" * (1024 * 1024 + 1), media_type="application/octet-stream")
    assert apply(plane(), data, 1, secrets=(cert, key, big)).errors[0].code == "SECRET_TOO_LARGE"
    assert node.status()["managed"]["state"] == "waiting_for_snapshot"
