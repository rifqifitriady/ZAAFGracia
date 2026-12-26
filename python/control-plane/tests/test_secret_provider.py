"""Secrets in the snapshot the distributor sends (E2 spec 9.3, 9.6): the pinned values, the bundle
digest, and the hold-back of a node from a revoked version."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import pytest
from conftest import RunningDistributor, example_document, execute, insert_set, publish_document, register_node, rows, seed_secret
from fake_node import FakeNode, apply_result
from fastapi.testclient import TestClient
from pki import TestCa

from gateway_control.distributor import server as server_module
from gateway_control.distributor.identity import REQUIRED_TLS_VERSION, peer_identity
from gateway_control.secret_digest import secrets_sha256

Start = Callable[..., RunningDistributor]
Connect = Callable[..., FakeNode]
PINS = (("edge-cert", 1), ("edge-key", 1))


def refs(n: int = 1) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"refs-{n}"
    document["spec"]["listeners"][0]["protocol"] = "HTTPS"
    document["spec"]["listeners"][0]["tls"] = {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}
    return document


def plain(n: int = 1) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"plain-{n}"
    return document


def eventually(check: Callable[[], bool], seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "the condition did not become true"
        time.sleep(0.05)


@pytest.fixture
def payments(database: str) -> str:
    set_id = insert_set(database, "payments")
    register_node(database, "edge-1", set_id)
    return set_id


@pytest.fixture
def start(start_distributor: Callable[..., RunningDistributor], make_settings: Callable[..., Any], distributor_section: dict[str, Any], secrets_section: dict[str, Any]) -> Start:
    """A distributor that has the `secrets` section, so it can open stored values."""
    return lambda **options: start_distributor(settings=make_settings(distributor=distributor_section, secrets=secrets_section), **options)


def held(database: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT held_reason FROM node_status WHERE node_id = 'edge-1'")


def test_a_snapshot_carries_the_pinned_values_and_their_digest(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    cert = seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    key = seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start())
    snapshot = node.snapshot()
    got = {s.secret_id: (s.version, s.media_type, bytes(s.value), bytes(s.sha256)) for s in snapshot.secrets}
    assert got == {
        "edge-cert": ("1", "application/x-pem-file", b"fake-cert-pem", cert),
        "edge-key": ("1", "application/x-pem-file", b"fake-key-pem", key),
    }
    assert bytes(snapshot.secrets_sha256) == secrets_sha256([("edge-cert", "1", cert), ("edge-key", "1", key)])
    assert "secret_bundle" in snapshot.required_capabilities


def test_a_snapshot_without_references_carries_no_secrets_and_an_empty_digest(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-key", b"fake-key-pem")  # stored, but this revision does not pin it
    publish_document(database, payments, plain())
    snapshot = connect_node(start()).snapshot()
    assert (len(snapshot.secrets), bytes(snapshot.secrets_sha256)) == (0, b"")


def test_a_retired_version_that_a_revision_pins_is_still_sent(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    execute(database, "UPDATE secret_versions SET retired_at = now() WHERE set_id = %s", (payments,))
    assert len(connect_node(start()).snapshot().secrets) == 2


def test_a_revoked_version_is_not_sent_until_a_newer_revision_replaces_it(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(1), pins=PINS)
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s AND secret_id = 'edge-key'", (payments,))
    node = connect_node(start())
    node.no_snapshot(2.0)
    assert rows(database, "SELECT held_reason, last_sent_generation FROM node_status WHERE node_id = 'edge-1'") == [("secret_revoked", None)]
    seed_secret(database, payments, "edge-key", b"fake-key-two", version=2)
    publish_document(database, payments, refs(2), pins=(("edge-cert", 1), ("edge-key", 2)))
    snapshot = node.snapshot()
    assert snapshot.revision.generation == 2
    assert {s.secret_id: bytes(s.value) for s in snapshot.secrets}["edge-key"] == b"fake-key-two"
    eventually(lambda: held(database) == [(None,)])


def test_a_connection_starts_with_no_hold(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    execute(database, "INSERT INTO node_status (node_id, held_reason) VALUES ('edge-1', 'secret_revoked')")
    publish_document(database, payments, plain())
    connect_node(start()).snapshot()
    eventually(lambda: held(database) == [(None,)])


def test_a_value_the_distributor_cannot_open_is_not_sent(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate", kek=b"\x09" * 32)
    seed_secret(database, payments, "edge-key", b"fake-key-pem", kek=b"\x09" * 32)
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start())
    node.no_snapshot(2.0)
    assert held(database) == [("secret_unavailable",)], "a key fault is told apart from a revocation"


def test_a_distributor_without_a_secrets_section_does_not_send_a_document_that_needs_the_bundle(
    start_distributor: Callable[..., RunningDistributor], connect_node: Connect, database: str, payments: str
) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start_distributor())  # no `secrets` section in its settings
    node.no_snapshot(2.0)
    assert held(database) == [("secret_provider_missing",)]
    publish_document(database, payments, plain(2))
    assert connect_node(start_distributor()).snapshot().revision.generation == 2, "a document without references is still offered"


def test_the_peer_identity_reads_the_negotiated_tls_version(test_ca: TestCa) -> None:
    """Decision D-D, the reader: a stubbed auth context (the key spike S3 asserts on a real stream)."""
    pem = test_ca.issue_client("tls-node", ["zaaf://node/tls-node"]).cert_file.read_bytes()
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.3"]}).tls_version == REQUIRED_TLS_VERSION
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.2"]}).tls_version == "TLSv1.2"
    assert peer_identity({"x509_pem_cert": [pem]}).tls_version is None, "absent: unknown, which the distributor treats as not 1.3"
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"\xff"]}).tls_version is None
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.3", b"TLSv1.2"]}).tls_version is None


def test_a_stream_below_tls_13_is_not_sent_secrets(
    start: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision D-D on the distributor side. A raw TLS client cannot speak the gRPC stream, so the context
    is stubbed: the identity the stream gets says `TLSv1.2`, as it would for a client capped at 1.2."""
    from dataclasses import replace

    real = server_module.peer_identity
    monkeypatch.setattr(server_module, "peer_identity", lambda context: replace(real(context), tls_version="TLSv1.2"))
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start())
    node.no_snapshot(2.0)
    assert held(database) == [("tls_version",)]
    publish_document(database, payments, plain(2))
    assert node.snapshot().revision.generation == 2, "a revision without secrets is still sent on that stream"
    eventually(lambda: held(database) == [(None,)])


def test_an_unknown_tls_version_is_treated_as_below_13(
    start: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    real = server_module.peer_identity
    monkeypatch.setattr(server_module, "peer_identity", lambda context: replace(real(context), tls_version=None))
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    connect_node(start()).no_snapshot(2.0)
    assert held(database) == [("tls_version",)]


def test_a_node_can_apply_what_it_was_sent(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start())
    node.send(apply_result("edge-1", node.snapshot()))
    eventually(lambda: rows(database, "SELECT last_result, active_generation FROM node_status WHERE node_id = 'edge-1'") == [("ack", 1)])


def test_the_node_list_shows_why_a_node_is_held(make_client: Callable[..., TestClient], token_for: Callable[..., dict[str, str]], database: str, payments: str) -> None:
    execute(database, "INSERT INTO node_status (node_id, held_reason) VALUES ('edge-1', 'secret_revoked')")
    body = make_client().get(f"/api/v1/deployment-sets/{payments}/nodes", headers=token_for("root", "gc-admins")).json()
    assert [(item["node_id"], item["held_reason"]) for item in body["items"]] == [("edge-1", "secret_revoked")]
