"""The credential channel end to end on one stream: a real distributor, real PostgreSQL 17 and a fake node (E2 spec 5.2)."""

from __future__ import annotations

import asyncio
import queue
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import RunningDistributor, insert_set, publish_document, register_node, rows
from fake_node import FakeNode, apply_result
from psycopg.rows import dict_row
from test_distributor import wait_until

from gateway_control import api_keys
from gateway_control.distributor import credential_lane
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.settings import Settings
from gateway_control.store import credentials as store

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb

WRAP = FileKeyWrap({"kek-test": bytes(range(32))}, "kek-test")
KEY_SET = "partners"
DOCUMENT: dict[str, Any] = {
    "apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "metadata": {"name": "keys"},
    "spec": {"routes": [], "credential_sets": [{"id": KEY_SET, "kind": "api_key"}]},
}


def db(dsn: str, work: Callable[[psycopg.AsyncConnection[dict[str, Any]]], Any]) -> Any:
    async def run() -> Any:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
            async with conn.transaction():
                return await work(conn)

    return asyncio.run(run())


def seed(dsn: str, set_id: str, verifier: bytes = bytes([9]) * 32) -> str:
    """A key set with one verifier key, a consumer and one credential; returns the credential's lookup id as text."""

    async def work(conn: psycopg.AsyncConnection[dict[str, Any]]) -> str:
        sid = UUID(set_id)
        await store.create_key_set(conn, sid, KEY_SET, 366, "test")
        await store.add_verifier_key(conn, sid, KEY_SET, 1, WRAP.seal(verifier, aad=api_keys.verifier_key_aad(sid, KEY_SET, 1)))
        await store.create_consumer(conn, sid, KEY_SET, "acme", "default", None, ["orders:read"], [], "test")
        return await add_credential(conn, sid, verifier)

    return str(db(dsn, work))


async def add_credential(conn: psycopg.AsyncConnection[dict[str, Any]], sid: UUID, verifier: bytes = bytes([9]) * 32) -> str:
    new = api_keys.generate()
    await store.insert_credential(conn, sid, KEY_SET, new.lookup_id, "acme", 1, api_keys.mac(verifier, new.lookup_id, new.secret), None, "test", datetime.now(UTC) + timedelta(days=3))
    await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR UPDATE", (sid, KEY_SET))
    await store.commit_change(conn, sid, KEY_SET, [("upsert_credential", api_keys.lookup_text(new.lookup_id))])
    return api_keys.lookup_text(new.lookup_id)


def revoke_first(dsn: str, set_id: str) -> str:
    async def work(conn: psycopg.AsyncConnection[dict[str, Any]]) -> str:
        sid = UUID(set_id)
        await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR UPDATE", (sid, KEY_SET))
        target = (await store.list_credentials(conn, sid, KEY_SET))[0]
        await store.revoke_credential(conn, sid, KEY_SET, target.lookup_id, "test")
        await store.commit_change(conn, sid, KEY_SET, [("revoke", api_keys.lookup_text(target.lookup_id))])
        return api_keys.lookup_text(target.lookup_id)

    return str(db(dsn, work))


def credential_message(node: FakeNode, field: str, timeout: float = 10) -> Any:
    """The next control message with `field` set (heartbeats and others are skipped)."""
    deadline = time.monotonic() + timeout
    while True:
        message = node.recv(max(0.1, deadline - time.monotonic()))
        assert message is not None, f"the stream ended: {node.ended()}"
        if message.HasField(field):
            return getattr(message, field)
        assert time.monotonic() < deadline, f"no {field}"


def result(node_id: str, message: Any, *, ack: bool = True, code: str = "") -> pb.NodeMessage:
    r = pb.CredentialApplyResult(node_id=node_id, key_set_id=message.key_set_id, epoch=message.epoch, generation=message.generation,
                                 status=pb.APPLY_STATUS_ACK if ack else pb.APPLY_STATUS_NACK)
    if code:
        r.errors.add(code=code, message="x")
    return pb.NodeMessage(credential_result=r)


@pytest.fixture
def world(database: str, make_settings: Callable[..., Settings], distributor_section: dict[str, Any], secrets_section: dict[str, Any],
          start_distributor: Callable[..., RunningDistributor], monkeypatch: pytest.MonkeyPatch) -> Any:
    set_id = insert_set(database, "partners-set")
    register_node(database, "edge-1", set_id)
    credential = seed(database, set_id)
    monkeypatch.setattr(credential_lane, "SPACING_SECONDS", 0.05)
    running = start_distributor(settings=make_settings(distributor=distributor_section, secrets=secrets_section))

    class World:
        pass

    w = World()
    w.dsn, w.set_id, w.running, w.credential = database, set_id, running, credential  # type: ignore[attr-defined]
    return w


def test_a_snapshot_that_declares_a_key_set_waits_for_its_acknowledgement(world: Any, connect_node: Callable[..., FakeNode]) -> None:
    publish_document(world.dsn, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1")
    full = credential_message(node, "credential_set")
    assert full.key_set_id == KEY_SET and full.generation == 2 and len(full.credentials) == 1 and len(full.verifier_keys) == 1
    assert [c.id for c in full.consumers] == ["acme"] and full.credentials[0].consumer_index == 0
    wait_until(lambda: rows(world.dsn, "SELECT held_reason FROM node_status WHERE node_id = 'edge-1'") == [("credentials_pending",)], timeout=10)
    node.no_snapshot(0.5)  # not before the acknowledgement
    node.send(result("edge-1", full))
    snapshot = node.snapshot()
    node.send(apply_result("edge-1", snapshot))
    wait_until(lambda: rows(world.dsn, "SELECT held_reason FROM node_status WHERE node_id = 'edge-1'") == [(None,)], timeout=10)
    wait_until(lambda: rows(world.dsn, "SELECT key_set, generation, result FROM node_credential_status") == [(KEY_SET, 2, "ack")], timeout=10)


def test_a_revocation_reaches_a_connected_node_as_one_delta(world: Any, connect_node: Callable[..., FakeNode]) -> None:
    publish_document(world.dsn, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1")
    node.send(result("edge-1", credential_message(node, "credential_set")))
    revoked = revoke_first(world.dsn, world.set_id)
    delta = credential_message(node, "credential_delta")
    assert (delta.base_generation, delta.generation) == (2, 3) and [api_keys.lookup_text(bytes(r.lookup_id)) for r in delta.revoked] == [revoked]
    assert len(delta.result_sha256) == 32
    node.send(result("edge-1", delta))
    wait_until(lambda: rows(world.dsn, "SELECT generation FROM node_credential_status") == [(3,)], timeout=10)


def test_changes_during_an_unacknowledged_message_are_coalesced(world: Any, connect_node: Callable[..., FakeNode]) -> None:
    publish_document(world.dsn, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1")
    full = credential_message(node, "credential_set")
    for _ in range(3):
        db(world.dsn, lambda conn: add_credential(conn, UUID(world.set_id)))
    time.sleep(0.5)
    node.send(result("edge-1", full))
    delta = credential_message(node, "credential_delta")
    assert (delta.base_generation, delta.generation, len(delta.upserted_credentials)) == (2, 5, 3)  # one message, not three


def test_a_node_that_holds_the_newest_generation_gets_no_set_but_a_beacon(world: Any, connect_node: Callable[..., FakeNode], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credential_lane, "BEACON_SECONDS", 0.3)
    publish_document(world.dsn, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1")
    first = credential_message(node, "credential_set")
    node.send(result("edge-1", first))
    beacon = credential_message(node, "credential_status", timeout=15)
    assert (beacon.key_set_id, beacon.generation) == (KEY_SET, first.generation)
    node.close()
    again = connect_node(world.running, "edge-1", first=None)
    again.send(pb.NodeMessage(hello=pb.Hello(node_id="edge-1", runtime_version="0.2.0", supported_payload_formats=["gateway.example.org/v1alpha1+json"],
                                              capabilities=["routing", "managed", "credential_sets"],
                                              credential_state=[pb.CredentialState(key_set_id=KEY_SET, epoch=first.epoch, generation=first.generation)])))
    nxt = credential_message(again, "credential_status", timeout=15)  # it already held the newest generation: no full set
    assert nxt.generation == first.generation


def test_a_nack_of_a_full_set_closes_the_stream(world: Any, connect_node: Callable[..., FakeNode]) -> None:
    publish_document(world.dsn, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1")
    node.send(result("edge-1", credential_message(node, "credential_set"), ack=False, code="CREDENTIAL_SET_INVALID"))
    code, details = node.ended()
    assert (code.name, details) == ("UNAVAILABLE", "credential_nack")
    wait_until(lambda: rows(world.dsn, "SELECT result, error_code FROM node_credential_status") == [("nack", "CREDENTIAL_SET_INVALID")], timeout=10)


def test_a_delta_that_fails_its_digest_is_answered_with_the_full_set_once(world: Any, connect_node: Callable[..., FakeNode]) -> None:
    publish_document(world.dsn, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1")
    node.send(result("edge-1", credential_message(node, "credential_set")))
    db(world.dsn, lambda conn: add_credential(conn, UUID(world.set_id)))
    delta = credential_message(node, "credential_delta")
    node.send(result("edge-1", delta, ack=False, code="CREDENTIAL_SET_INVALID"))
    full = credential_message(node, "credential_set")
    assert full.generation == delta.generation and len(full.credentials) == 2
    # The node refuses that full set too: the stream closes, and no second full set was sent before it did.
    node.send(result("edge-1", full, ack=False, code="CREDENTIAL_SET_INVALID"))
    code, details = node.ended()
    assert (code.name, details) == ("UNAVAILABLE", "credential_nack")
    while (message := node.inbox.get_nowait()) is not None:
        assert not message.HasField("credential_set"), "a second full set followed the refused one"


def test_silence_after_a_message_closes_the_stream_at_the_deadline(world: Any, connect_node: Callable[..., FakeNode], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credential_lane, "RESULT_TIMEOUT_SECONDS", 0.5)
    publish_document(world.dsn, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1")
    credential_message(node, "credential_set")
    code, details = node.ended()
    assert (code.name, details) == ("DEADLINE_EXCEEDED", "credential_apply_timeout")


def test_a_node_without_the_capability_is_shown_incompatible_and_gets_nothing(world: Any, connect_node: Callable[..., FakeNode]) -> None:
    publish_document(world.dsn, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1", capabilities=("routing", "managed"))
    # Every message of the first seconds is looked at, the full set a capable node gets right after its Hello included.
    deadline = time.monotonic() + 1.0
    while (left := deadline - time.monotonic()) > 0:
        try:
            message = node.inbox.get(timeout=left)
        except queue.Empty:
            break
        if message is None:
            break
        for kind in ("snapshot", "credential_set", "credential_delta"):
            assert not message.HasField(kind), f"an incompatible node was sent a {kind}"
    wait_until(
        lambda: rows(world.dsn, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [("incompatible", ["credential_sets"])],
        timeout=10,
    )
    assert rows(world.dsn, "SELECT count(*) FROM node_credential_status") == [(0,)]


def test_a_key_set_of_another_deployment_set_is_never_sent(world: Any, connect_node: Callable[..., FakeNode], database: str) -> None:
    own = world.credential
    other = insert_set(database, "other-set")
    foreign = seed(database, other, bytes([7]) * 32)
    assert foreign != own
    publish_document(database, world.set_id, DOCUMENT)
    node = connect_node(world.running, "edge-1")
    full = credential_message(node, "credential_set")
    assert [api_keys.lookup_text(bytes(c.lookup_id)) for c in full.credentials] == [own]  # its own set's credential, not the other's
    assert [bytes(v.key) for v in full.verifier_keys] == [bytes([9]) * 32]  # opened to its own set's bytes
