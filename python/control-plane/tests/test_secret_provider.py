"""Secrets in the snapshot the distributor sends (E2 spec 9.3, 9.6): the pinned values, the bundle
digest, and the hold-back of a node from a revoked version."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from conftest import RunningDistributor, example_document, execute, insert_set, publish_document, register_node, rows, seed_secret
from fake_node import FakeNode, apply_result
from fastapi.testclient import TestClient
from pki import TestCa

from gateway_control.distributor.plan_cache import SecretOpenError, SetSnapshot
from gateway_control.secret_digest import secrets_sha256
from gateway_control.secret_keys import FileKeyWrap, value_aad
from gateway_control.store.secrets import Pin, SealedPin

from gateway_distributor import server as server_module
from gateway_distributor.identity import REQUIRED_TLS_VERSION, peer_identity
from gateway_distributor.interfaces import AlwaysServing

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
    """The reader of the negotiated TLS version: a stubbed auth context (the key the assumptions test asserts on a real stream)."""
    pem = test_ca.issue_client("tls-node", ["zaaf://node/tls-node"]).cert_file.read_bytes()
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.3"]}).tls_version == REQUIRED_TLS_VERSION
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.2"]}).tls_version == "TLSv1.2"
    assert peer_identity({"x509_pem_cert": [pem]}).tls_version is None, "absent: unknown, which the distributor treats as not 1.3"
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"\xff"]}).tls_version is None
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.3", b"TLSv1.2"]}).tls_version is None


def test_a_stream_below_tls_13_is_not_sent_secrets(
    start: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The TLS 1.3 requirement on the distributor side. A raw TLS client cannot speak the gRPC stream, so the context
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


def log_lines(capsys: pytest.CaptureFixture[str], event: str) -> list[dict[str, Any]]:
    return [json.loads(x) for x in capsys.readouterr().err.splitlines() if f'"event":"{event}"' in x]


def test_a_hold_is_cleared_when_the_node_is_put_back_on_a_revision_it_is_not_sent_again(
    start: Start, connect_node: Connect, database: str, payments: str
) -> None:
    """A node held at a canary target is put back on its baseline when a newer rollout leaves it outside the
    cohort (a halt does the same for a node that is not in the cohort). That offer is older than the one the
    stream had, so nothing is sent, and the hold must not stay in `/nodes` until the node reconnects."""
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, plain(1))
    publish_document(database, payments, refs(2), cohort=("edge-1",), pins=PINS)
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s AND secret_id = 'edge-key'", (payments,))
    node = connect_node(start())
    node.no_snapshot(1.0)
    assert held(database) == [("secret_revoked",)]
    publish_document(database, payments, plain(3), cohort=("another-node",))  # edge-1 is back on generation 1
    eventually(lambda: held(database) == [(None,)])
    node.no_snapshot(0.5)


def test_a_hold_stays_when_the_revision_the_node_is_put_back_on_is_held_too(
    start: Start, connect_node: Connect, database: str, payments: str
) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(1), pins=PINS)
    publish_document(database, payments, refs(2), cohort=("edge-1",), pins=PINS)
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s AND secret_id = 'edge-key'", (payments,))
    node = connect_node(start())
    node.no_snapshot(1.0)
    publish_document(database, payments, plain(3), cohort=("another-node",))
    node.no_snapshot(1.0)
    assert held(database) == [("secret_revoked",)], "generation 1 pins the same revoked version"


def test_a_held_snapshot_is_logged_with_ids_and_versions_only(
    start: Start, connect_node: Connect, database: str, payments: str, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s AND secret_id = 'edge-key'", (payments,))
    capsys.readouterr()
    connect_node(start()).no_snapshot(1.0)
    seen = capsys.readouterr().err
    events = [json.loads(x) for x in seen.splitlines() if '"event":"snapshot_held"' in x]
    assert [(e["reason"], e["secret_id"], e["secret_version"], e["node_id"]) for e in events] == [("secret_revoked", "edge-key", 1, "edge-1")]
    assert "fake-key-pem" not in seen and "fake-cert-pem" not in seen


def test_a_snapshot_held_for_a_missing_provider_is_logged(
    start_distributor: Callable[..., RunningDistributor], connect_node: Connect, database: str, payments: str, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    capsys.readouterr()
    connect_node(start_distributor()).no_snapshot(1.0)
    seen = capsys.readouterr().err
    events = [json.loads(x) for x in seen.splitlines() if '"event":"snapshot_held"' in x]
    assert [(e["reason"], e["node_id"]) for e in events] == [("secret_provider_missing", "edge-1")]
    assert "fake-" not in seen


def test_a_value_that_cannot_be_opened_is_logged_with_its_id_and_version_only(
    start: Start, connect_node: Connect, database: str, payments: str, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate", kek=b"\x09" * 32)
    seed_secret(database, payments, "edge-key", b"fake-key-pem", kek=b"\x09" * 32)
    publish_document(database, payments, refs(), pins=PINS)
    capsys.readouterr()
    connect_node(start()).no_snapshot(1.0)
    seen = capsys.readouterr().err
    events = [json.loads(x) for x in seen.splitlines() if '"event":"secret_open_failed"' in x]
    assert [(e["secret_id"], e["secret_version"], e["node_id"]) for e in events] == [("edge-cert", 1, "edge-1")]
    assert "fake-" not in seen


def test_a_value_whose_digest_differs_from_its_pin_is_held_and_not_sent(
    start: Start, connect_node: Connect, database: str, payments: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stored digest says one value and the ciphertext opens to another: the pin copies that digest, and the
    distributor must hold the node back instead of sending bytes the node would reject."""
    from conftest import KEK_TEST

    key_wrap = FileKeyWrap({"kek-test": KEK_TEST}, "kek-test")
    for secret_id, kind in (("edge-cert", "tls_certificate"), ("edge-key", "tls_private_key")):
        sealed = key_wrap.seal(b"fake-" + secret_id.encode(), aad=value_aad(UUID(payments), secret_id, 1, kind))
        execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, %s, %s, 'test')", (payments, secret_id, kind))
        execute(
            database,
            """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key,
                                            wrap_nonce, kek_id, created_by)
               VALUES (%s, %s, 1, 'application/x-pem-file', %s, %s, %s, %s, %s, %s, 'test')""",
            (payments, secret_id, hashlib.sha256(b"another value").digest(), sealed.ciphertext, sealed.nonce,
             sealed.wrapped_key, sealed.wrap_nonce, sealed.kek_id),
        )
    publish_document(database, payments, refs(), pins=PINS)
    capsys.readouterr()
    node = connect_node(start())
    node.no_snapshot(1.0)
    assert held(database) == [("secret_unavailable",)]
    assert rows(database, "SELECT last_sent_generation FROM node_status WHERE node_id = 'edge-1'") == [(None,)]
    seen = capsys.readouterr().err
    assert '"event":"secret_open_failed"' in seen and "fake-edge" not in seen


def test_the_hold_is_written_after_the_failure_is_handled_so_no_opened_value_stays_in_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first pin opens and the second fails. While the status write is awaited, no exception is being
    handled, so no traceback keeps the frame that holds the first value."""
    first = b"fake-first-value"
    handled: list[BaseException | None] = []

    async def no_hold(d: Any, session: Any, snapshot: Any) -> bool:
        return False

    async def write_hold(session: Any, reason: str | None) -> None:
        handled.append(sys.exception())
        await asyncio.sleep(0)

    def open_value(set_id: UUID, pinned: SealedPin) -> bytes:
        if pinned.pin.secret_id == "edge-cert":
            return first
        raise SecretOpenError(pinned.pin.secret_id, pinned.pin.version)

    monkeypatch.setattr(server_module, "_held", no_hold)
    pins = tuple(
        SealedPin(Pin(secret_id, 1, hashlib.sha256(first).digest()), "tls_private_key", "application/x-pem-file", None)  # type: ignore[arg-type]
        for secret_id in ("edge-cert", "edge-key")
    )
    snapshot = SetSnapshot(uuid4(), 1, 1, b"\x00" * 32, b"{}", (), None, pins)
    d = SimpleNamespace(gate=AlwaysServing(), secrets=SimpleNamespace(open_value=open_value), status=SimpleNamespace(held=write_hold))
    session = SimpleNamespace(node_id="edge-1", set_id=snapshot.set_id, held=None, is_desired=lambda s: s is snapshot)
    assert asyncio.run(server_module._send(d, session, snapshot, None)) is None  # type: ignore[arg-type]
    assert handled == [None]
    assert session.held == snapshot.key
    assert first.decode() not in capsys.readouterr().err
