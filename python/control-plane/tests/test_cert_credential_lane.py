"""What a stream is owed for a client certificate key set: only a node that reports the capability is sent it, and a
node that refuses the kind is reported once and sent nothing more for that generation on that stream."""

from __future__ import annotations

from uuid import UUID

from conftest import insert_set, register_node, rows
from test_cert_credential_sets import KEY_SET as CERT_SET
from test_cert_credential_sets import CertNode, add_entry, make_set
from test_credential_consumer import World, run, seed
from test_credential_sets import KEY_SET as API_SET
from test_credential_sets import connect

from gateway_control.distributor.credential_consumer import CLOSE_NACK, lanes_of

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb

WITHOUT = ("routing", "credential_sets")
WITH = ("routing", "credential_sets", "client_cert_sets")


async def seed_certs(dsn: str, set_id: UUID) -> bytes:
    conn = await connect(dsn)
    try:
        await make_set(conn, set_id)
        return await add_entry(conn, set_id, "orders", "san_uri", "spiffe://acme/orders")
    finally:
        await conn.close()


def test_a_node_without_the_client_cert_capability_is_not_sent_the_set(database: str) -> None:
    set_id = UUID(insert_set(database, "cert-lane-capability"))
    register_node(database, "edge-old", str(set_id))
    register_node(database, "edge-new", str(set_id))

    async def scenario(w: World) -> None:
        entry = await seed_certs(database, set_id)
        await seed(database, set_id)  # an API key set of the same deployment set, which the old node does hold
        old = w.session("edge-old", set_id, capabilities=WITHOUT)
        await w.declare(old, needs=(CERT_SET, API_SET))
        assert sorted(lanes_of(old).lanes) == [API_SET]
        sent = await w.pump(old, after_snapshot=True)
        assert [m.credential_set.key_set_id for m in sent] == [API_SET]
        assert [m.credential_set.kind for m in sent] == [pb.CREDENTIAL_KIND_API_KEY]
        assert await w.pump(old, after_snapshot=True) == []
        assert rows(database, "SELECT node_id, key_set FROM node_credential_status") == []  # no row is written for a set it is not sent

        new = w.session("edge-new", set_id, capabilities=WITH)
        await w.declare(new, needs=(CERT_SET,))
        [message] = await w.pump(new, after_snapshot=True)
        assert message.credential_set.key_set_id == CERT_SET and message.credential_set.kind == pb.CREDENTIAL_KIND_CLIENT_CERT
        node = CertNode()
        node.apply_full(message.credential_set)
        assert list(node.certs) == [entry]
        assert await w.answer(new, message) is None
        assert rows(database, "SELECT node_id, key_set, result FROM node_credential_status") == [("edge-new", CERT_SET, "ack")]

    run(database, scenario)


def test_a_node_that_refuses_the_kind_is_reported(database: str) -> None:
    set_id = UUID(insert_set(database, "cert-lane-nack"))
    register_node(database, "edge-1", str(set_id))

    async def scenario(w: World) -> None:
        await seed_certs(database, set_id)
        session = w.session("edge-1", set_id, capabilities=WITH)
        snapshot = await w.declare(session, needs=(CERT_SET,))
        [message] = await w.pump(session, after_snapshot=True)
        assert message.credential_set.kind == pb.CREDENTIAL_KIND_CLIENT_CERT
        # A node that lists the capability but cannot take the kind (a build that does not know it) answers with its code.
        assert await w.answer(session, message, ack=False, code="CREDENTIAL_SET_INVALID") == CLOSE_NACK
        [(result, code, generation)] = rows(database, "SELECT result, error_code, generation FROM node_credential_status WHERE node_id = 'edge-1'")
        assert (result, code, generation) == ("nack", "CREDENTIAL_SET_INVALID", message.credential_set.generation)
        # Nothing more is sent for that generation on the stream, and the snapshot that needs the set is not released.
        assert await w.pump(session, after_snapshot=True) == []
        assert await w.pump(session, after_snapshot=False) == []
        assert await w.consumer.hold_reason(session, snapshot) == "credentials_pending"
        assert not w.consumer.releasable(session, snapshot)

    run(database, scenario)
