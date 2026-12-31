"""The messages built from a client certificate key set: the full set, the delta and the digest the node recomputes.

The reference below mirrors what the node does with a client certificate set (`SetData` and `Delta::apply_to` in
gateway-policy). The digest is read from the vector file the node reads too."""

from __future__ import annotations

import asyncio
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import insert_set

from gateway_control import api_keys, credential_api
from gateway_control.credential_sets import (
    SetTooLarge,
    StateCert,
    StateConsumer,
    client_cert_set_digest,
    delta_message,
    full_message,
    load_state,
)
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.store import credentials as store
from test_credential_sets import WRAP, connect

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb

VECTOR = json.loads((Path(__file__).resolve().parents[3] / "contracts/config/test-vectors/client-cert-set-v1.json").read_text())
KEY_SET = "partner-certs"
SPKI = "0f" * 32
CERT_HASH = "c1" * 32
KIND_NAMES = {pb.CERT_MATCH_SAN_URI: "san_uri", pb.CERT_MATCH_SAN_DNS: "san_dns", pb.CERT_MATCH_SPKI_SHA256: "spki_sha256"}
DENIED_NAMES = {pb.CERT_REVOKED_CERT_SHA256: "cert_sha256", pb.CERT_REVOKED_SPKI_SHA256: "spki_sha256"}


def test_the_digest_equals_the_shared_vector() -> None:
    assert VECTOR["version"] == 1 and len(VECTOR["sets"]) >= 2
    for case in VECTOR["sets"]:
        consumers = [StateConsumer(c["id"], c["tenant"], tuple(c["scopes"]), tuple(c["roles"])) for c in case["consumers"]]
        certs = [
            StateCert(bytes.fromhex(e["id_hex"]), e["match_kind"], bytes.fromhex(e["match_value_hex"]), e["consumer"], e["expires_at"])
            for e in case["entries"]
        ]
        tombstones = {bytes.fromhex(t["id_hex"]): t["until"] for t in case["tombstones"]}
        denied = {("cert_sha256" if d["kind"] == "cert" else "spki_sha256", bytes.fromhex(d["hash_hex"])): d["until"] for d in case["denied"]}
        assert client_cert_set_digest(consumers, certs, tombstones, denied).hex() == case["sha256_hex"], case["name"]


class CertNode:
    """What a node holds of a certificate set after `apply_full` and `apply_delta`."""

    def __init__(self) -> None:
        self.consumers: dict[str, StateConsumer] = {}
        self.certs: dict[bytes, StateCert] = {}
        self.tombstones: dict[bytes, int] = {}
        self.denied: dict[tuple[str, bytes], int] = {}
        self.generation = 0

    def prune(self, as_of: int) -> None:
        self.certs = {k: c for k, c in self.certs.items() if c.expires_at > as_of}
        self.tombstones = {k: u for k, u in self.tombstones.items() if u > as_of}
        self.denied = {k: u for k, u in self.denied.items() if u > as_of}

    def digest(self) -> bytes:
        return client_cert_set_digest(self.consumers.values(), self.certs.values(), self.tombstones, self.denied)

    @staticmethod
    def _cert(entry: pb.CredentialEntry, consumer: str) -> StateCert:
        return StateCert(bytes(entry.lookup_id), KIND_NAMES[entry.match_kind], bytes(entry.match_value), consumer, entry.expires_at_unix)

    def apply_full(self, m: pb.CredentialSet) -> None:
        self.__init__()  # type: ignore[misc]
        assert m.kind == pb.CREDENTIAL_KIND_CLIENT_CERT and not m.verifier_keys
        for c in m.consumers:
            self.consumers[c.id] = StateConsumer(c.id, c.tenant, tuple(c.scopes), tuple(c.roles))
        ids = [c.id for c in m.consumers]
        for e in m.credentials:
            assert e.vk_version == 0 and not e.mac and e.match_kind
            self.certs[bytes(e.lookup_id)] = self._cert(e, ids[e.consumer_index])
        for r in m.revoked:
            if r.revoked_kind:
                assert not r.lookup_id
                self.denied[(DENIED_NAMES[r.revoked_kind], bytes(r.revoked_value))] = r.until_unix
            else:
                self.tombstones[bytes(r.lookup_id)] = r.until_unix
        self.prune(m.issued_at_unix)
        self.generation = m.generation

    def apply_delta(self, d: pb.CredentialDelta) -> None:
        assert d.base_generation == self.generation and not d.added_verifier_keys and not d.retired_vk_versions
        for lookup_id in d.removed_lookup_ids:
            self.certs.pop(bytes(lookup_id), None)
        for r in d.revoked:
            if r.revoked_kind:
                self.denied[(DENIED_NAMES[r.revoked_kind], bytes(r.revoked_value))] = r.until_unix
            else:
                self.certs.pop(bytes(r.lookup_id), None)
                self.tombstones[bytes(r.lookup_id)] = r.until_unix
        for e in d.upserted_credentials:
            self.certs[bytes(e.lookup_id)] = self._cert(e, e.consumer_id)
        for consumer_id in d.removed_consumer_ids:
            self.consumers.pop(consumer_id, None)
        for c in d.upserted_consumers:
            self.consumers[c.id] = StateConsumer(c.id, c.tenant, tuple(c.scopes), tuple(c.roles))
        self.prune(d.issued_at_unix)
        self.generation = d.generation


def in_days(days: float) -> datetime:
    return datetime.now(UTC) + timedelta(days=days)


async def make_set(conn: psycopg.AsyncConnection[dict[str, Any]], set_id: UUID) -> None:
    async with conn.transaction():
        await store.create_key_set(conn, set_id, KEY_SET, 366, "test", store.KIND_CLIENT_CERT)
        await store.create_consumer(conn, set_id, KEY_SET, "orders", "acme", None, ["orders:write", "orders:read"], [], "test")
        await store.create_consumer(conn, set_id, KEY_SET, "billing", "default", None, [], ["ops"], "test")
        await store.commit_change(conn, set_id, KEY_SET, [("upsert_consumer", "orders"), ("upsert_consumer", "billing")])


async def add_entry(
    conn: psycopg.AsyncConnection[dict[str, Any]], set_id: UUID, consumer: str, kind: str, value: str, expires_at: datetime | None = None
) -> bytes:
    entry_id = secrets.token_bytes(10)
    async with conn.transaction():
        await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR NO KEY UPDATE", (set_id, KEY_SET))
        await store.insert_cert_credential(conn, set_id, KEY_SET, entry_id, consumer, kind, value, None, "test", expires_at or in_days(30))
        await store.commit_change(conn, set_id, KEY_SET, [("upsert_cert_credential", api_keys.lookup_text(entry_id))])
    return entry_id


async def revoke_entry(conn: psycopg.AsyncConnection[dict[str, Any]], set_id: UUID, entry_id: bytes) -> None:
    async with conn.transaction():
        await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR NO KEY UPDATE", (set_id, KEY_SET))
        await store.revoke_cert_credential(conn, set_id, KEY_SET, entry_id, "test")
        await store.commit_change(conn, set_id, KEY_SET, [("cert_revoke", api_keys.lookup_text(entry_id))])


async def deny(conn: psycopg.AsyncConnection[dict[str, Any]], set_id: UUID, kind: str, value: str, until: datetime) -> None:
    prefix = "cert" if kind == "cert_sha256" else "spki"
    async with conn.transaction():
        await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR NO KEY UPDATE", (set_id, KEY_SET))
        await store.insert_cert_revocation(conn, set_id, KEY_SET, kind, value, until, "test")
        await store.commit_change(conn, set_id, KEY_SET, [("cert_revoke", f"{prefix}:{value}")])


async def load_from(conn: psycopg.AsyncConnection[dict[str, Any]], set_id: UUID, key_wrap: FileKeyWrap = WRAP) -> Any:
    return await load_state(conn, key_wrap, set_id, KEY_SET, int(datetime.now(UTC).timestamp()))


def load(dsn: str, set_id: UUID, key_wrap: FileKeyWrap = WRAP) -> Any:
    async def main() -> Any:
        conn = await connect(dsn)
        try:
            return await load_from(conn, set_id, key_wrap)
        finally:
            await conn.close()

    return asyncio.run(main())


def test_the_full_set_has_the_client_cert_kind_and_no_verifier_key(database: str) -> None:
    set_id = UUID(insert_set(database, "cert-full"))

    async def build() -> tuple[bytes, bytes, bytes, bytes]:
        conn = await connect(database)
        try:
            await make_set(conn, set_id)
            by_uri = await add_entry(conn, set_id, "orders", "san_uri", "spiffe://acme/orders")
            by_key = await add_entry(conn, set_id, "orders", "spki_sha256", SPKI)
            by_dns = await add_entry(conn, set_id, "billing", "san_dns", "billing.acme.test")
            revoked = await add_entry(conn, set_id, "billing", "san_dns", "old.acme.test")
            await revoke_entry(conn, set_id, revoked)
            await add_entry(conn, set_id, "billing", "san_dns", "gone.acme.test", datetime.now(UTC) - timedelta(days=1))
            await deny(conn, set_id, "cert_sha256", CERT_HASH, in_days(10))
            await deny(conn, set_id, "spki_sha256", "ab" * 32, in_days(20))
            await deny(conn, set_id, "spki_sha256", "cd" * 32, datetime.now(UTC) - timedelta(days=1))
            return by_uri, by_key, by_dns, revoked
        finally:
            await conn.close()

    by_uri, by_key, by_dns, revoked = asyncio.run(build())
    state = load(database, set_id)
    message = full_message(state, WRAP, set_id)
    assert message.kind == pb.CREDENTIAL_KIND_CLIENT_CERT
    assert list(message.verifier_keys) == [] and state.sealed_keys == {} and state.key_digests == {}
    assert [c.id for c in message.consumers] == ["billing", "orders"]
    assert [bytes(e.lookup_id) for e in message.credentials] == sorted([by_uri, by_key, by_dns])
    by_id = {bytes(e.lookup_id): e for e in message.credentials}
    index = {c.id: i for i, c in enumerate(message.consumers)}
    assert (KIND_NAMES[by_id[by_uri].match_kind], bytes(by_id[by_uri].match_value), by_id[by_uri].consumer_index) == ("san_uri", b"spiffe://acme/orders", index["orders"])
    assert (KIND_NAMES[by_id[by_key].match_kind], bytes(by_id[by_key].match_value)) == ("spki_sha256", bytes.fromhex(SPKI))  # 32 raw bytes, not text
    assert (KIND_NAMES[by_id[by_dns].match_kind], bytes(by_id[by_dns].match_value), by_id[by_dns].consumer_index) == ("san_dns", b"billing.acme.test", index["billing"])
    assert all(e.vk_version == 0 and not e.mac and not e.consumer_id for e in message.credentials)
    tombstones = [r for r in message.revoked if not r.revoked_kind]
    assert [bytes(r.lookup_id) for r in tombstones] == [revoked] and not tombstones[0].revoked_value
    hashes = sorted((DENIED_NAMES[r.revoked_kind], bytes(r.revoked_value).hex()) for r in message.revoked if r.revoked_kind)
    assert hashes == [("cert_sha256", CERT_HASH), ("spki_sha256", "ab" * 32)]  # the lapsed one is not part of the set
    assert all(not r.lookup_id for r in message.revoked if r.revoked_kind)
    node = CertNode()
    node.apply_full(message)
    assert node.digest() == bytes(message.content_sha256) == state.digest


def test_a_disabled_consumers_entries_are_held_back_and_a_delta_removes_them(database: str) -> None:
    set_id = UUID(insert_set(database, "cert-held"))

    async def scenario() -> None:
        conn = await connect(database)
        try:
            await make_set(conn, set_id)
            entry = await add_entry(conn, set_id, "billing", "san_dns", "billing.acme.test")
            held = await load_from(conn, set_id)
            node = CertNode()
            node.apply_full(full_message(held, WRAP, set_id))
            assert entry in node.certs
            async with conn.transaction():
                await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR NO KEY UPDATE", (set_id, KEY_SET))
                await store.update_consumer(conn, set_id, KEY_SET, "billing", 1, "default", None, [], ["ops"], True)
                await store.commit_change(conn, set_id, KEY_SET, [("upsert_consumer", "billing")])
            state = await load_from(conn, set_id)
            assert entry not in state.certs and state.held_back == {"billing": [entry]}
            changes = await store.changes_between(conn, set_id, KEY_SET, node.generation, state.generation)
            delta = delta_message(state, node.generation, changes, WRAP, set_id)
            assert delta is not None and [bytes(i) for i in delta.removed_lookup_ids] == [entry] and list(delta.removed_consumer_ids) == ["billing"]
            node.apply_delta(delta)
            assert node.digest() == state.digest
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_a_delta_carries_upserts_and_revocations(database: str) -> None:
    set_id = UUID(insert_set(database, "cert-delta"))

    async def scenario() -> None:
        conn = await connect(database)
        try:
            await make_set(conn, set_id)
            kept = await add_entry(conn, set_id, "orders", "san_uri", "spiffe://acme/orders")
            to_revoke = await add_entry(conn, set_id, "billing", "san_dns", "billing.acme.test")
            base = await load_from(conn, set_id)
            node = CertNode()
            node.apply_full(full_message(base, WRAP, set_id))
            assert node.digest() == base.digest and set(node.certs) == {kept, to_revoke}

            added = await add_entry(conn, set_id, "orders", "spki_sha256", SPKI)
            await revoke_entry(conn, set_id, to_revoke)
            await deny(conn, set_id, "cert_sha256", CERT_HASH, in_days(10))
            await deny(conn, set_id, "spki_sha256", "ab" * 32, in_days(20))
            state = await load_from(conn, set_id)
            changes = await store.changes_between(conn, set_id, KEY_SET, node.generation, state.generation)
            assert [op for _, op, _ in changes] == ["upsert_cert_credential", "cert_revoke", "cert_revoke", "cert_revoke"]
            delta = delta_message(state, node.generation, changes, WRAP, set_id)
            assert delta is not None
            assert [bytes(e.lookup_id) for e in delta.upserted_credentials] == [added]
            [upserted] = delta.upserted_credentials
            assert (upserted.consumer_id, KIND_NAMES[upserted.match_kind], bytes(upserted.match_value)) == ("orders", "spki_sha256", bytes.fromhex(SPKI))
            assert upserted.consumer_index == 0 and upserted.vk_version == 0 and not upserted.mac
            assert [bytes(r.lookup_id) for r in delta.revoked if not r.revoked_kind] == [to_revoke]
            assert sorted((DENIED_NAMES[r.revoked_kind], bytes(r.revoked_value).hex()) for r in delta.revoked if r.revoked_kind) == [
                ("cert_sha256", CERT_HASH), ("spki_sha256", "ab" * 32)]
            assert not delta.added_verifier_keys and not delta.retired_vk_versions and bytes(delta.result_sha256) == state.digest
            node.apply_delta(delta)
            assert node.digest() == state.digest
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_a_set_over_the_size_limit_is_refused_before_sending(database: str) -> None:
    set_id = UUID(insert_set(database, "cert-large"))
    value = "spiffe://acme/" + "x" * 480

    async def build() -> None:
        conn = await connect(database)
        try:
            await make_set(conn, set_id)
            await conn.execute(
                """INSERT INTO consumers (set_id, key_set, id, created_by)
                   SELECT %s, %s, 'bulk-' || g, 'test' FROM generate_series(1, 400) AS g""",
                (set_id, KEY_SET),
            )
            await conn.execute(
                """INSERT INTO cert_credentials (set_id, key_set, id, consumer, match_kind, match_value, created_by, expires_at)
                   SELECT %s, %s, substring(int8send(g::bigint) FROM 1 FOR 8) || '\\x0000'::bytea, 'bulk-' || (1 + g %% 400),
                          'san_uri', %s || g, 'test', now() + interval '30 days'
                   FROM generate_series(1, 3900) AS g""",
                (set_id, KEY_SET, value),
            )
            assert await store.estimated_bytes(conn, set_id, KEY_SET) > store.MAX_SET_BYTES
        finally:
            await conn.close()

    asyncio.run(build())
    state = load(database, set_id)
    assert len(state.certs) == 3900
    with pytest.raises(SetTooLarge):
        full_message(state, WRAP, set_id)


def test_a_set_that_fits_is_sent_whole(database: str) -> None:
    set_id = UUID(insert_set(database, "cert-fits"))

    async def build() -> None:
        conn = await connect(database)
        try:
            await make_set(conn, set_id)
            await add_entry(conn, set_id, "orders", "san_uri", "spiffe://acme/" + "x" * 480)
            assert 0 < await store.estimated_bytes(conn, set_id, KEY_SET) < store.MAX_SET_BYTES
        finally:
            await conn.close()

    asyncio.run(build())
    assert full_message(load(database, set_id), WRAP, set_id).ByteSize() < store.MAX_SET_BYTES


def test_the_size_estimate_is_an_upper_bound_of_the_serialized_set(database: str) -> None:
    set_id = UUID(insert_set(database, "cert-bound"))

    async def build() -> int:
        conn = await connect(database)
        try:
            await make_set(conn, set_id)
            await conn.execute(
                "INSERT INTO consumers (set_id, key_set, id, created_by) SELECT %s, %s, 'bulk-' || g, 'test' FROM generate_series(0, 9) AS g", (set_id, KEY_SET)
            )
            for n in range(40):  # long URIs, short names, hashes: the three kinds of entry at their extremes
                await add_entry(conn, set_id, f"bulk-{n % 10}", "san_uri", f"spiffe://acme/{n:03d}/" + "x" * (480 - n))
            for n in range(5):
                await add_entry(conn, set_id, "orders", "san_dns", f"h{n}.a.test")
                await add_entry(conn, set_id, "billing", "spki_sha256", f"{n:02x}" * 32)
            for entry_id in [await add_entry(conn, set_id, "billing", "san_dns", f"gone{n}.a.test") for n in range(3)]:
                await revoke_entry(conn, set_id, entry_id)
            for n in range(6):
                await deny(conn, set_id, "cert_sha256" if n % 2 else "spki_sha256", f"{n + 16:02x}" * 32, in_days(3000 + n))
            return await store.estimated_bytes(conn, set_id, KEY_SET)
        finally:
            await conn.close()

    estimated = asyncio.run(build())
    message = full_message(load(database, set_id), WRAP, set_id)
    assert len(message.credentials) == 50 and len([r for r in message.revoked if r.revoked_kind]) == 6 and len([r for r in message.revoked if not r.revoked_kind]) == 3
    assert message.ByteSize() <= estimated


def test_the_per_entry_and_per_consumer_costs_are_the_ones_the_documents_state(database: str) -> None:
    """docs/OPERATIONS.md ("Limits") works out how many entries fit from these costs; if one changes, the documents change."""
    set_id = UUID(insert_set(database, "cert-costs"))
    claims = ["s" * 31 + str(n) for n in range(8)]
    roles = ["r" * 31 + str(n) for n in range(8)]

    async def measure() -> tuple[int, int, int, int]:
        conn = await connect(database)
        try:
            await make_set(conn, set_id)
            base = await store.estimated_bytes(conn, set_id, KEY_SET)
            async with conn.transaction():
                await store.create_consumer(conn, set_id, KEY_SET, "largest", "default", None, claims, roles, "test")
            with_consumer = await store.estimated_bytes(conn, set_id, KEY_SET)
            await add_entry(conn, set_id, "orders", "san_uri", "spiffe://acme/" + "u" * 498)
            with_uri = await store.estimated_bytes(conn, set_id, KEY_SET)
            await add_entry(conn, set_id, "orders", "san_dns", ".".join(["d" * 63] * 3 + ["d" * 61]))
            with_dns = await store.estimated_bytes(conn, set_id, KEY_SET)
            return with_consumer - base, with_uri - with_consumer, with_dns - with_uri, with_dns
        finally:
            await conn.close()

    consumer, uri, dns, _ = asyncio.run(measure())
    assert credential_api.MAX_CLAIM_BYTES == 512  # and the API takes 8 scopes and 8 roles at most
    credential_api.ConsumerCreate(id="largest", scopes=claims, roles=roles)
    with pytest.raises(ValueError):
        credential_api.ConsumerCreate(id="largest", scopes=[*claims, "x"], roles=roles)
    assert consumer == 96 + 512 + 8 * 16 == 736  # the most one consumer costs: 8 scopes and 8 roles of 32 bytes
    assert uri == 64 + 512 == 576  # a URI of the longest 512 characters
    assert dns == 64 + 253 == 317  # a DNS name of the longest 253 characters
    room = store.MAX_SET_BYTES - store.MAX_CONSUMERS * 120  # 1,000 consumers of about 120 bytes each
    assert (room // uri, room // dns) == (3_068, 5_575)
    room_largest = store.MAX_SET_BYTES - store.MAX_CONSUMERS * consumer
    assert (room_largest, room_largest // uri) == (1_151_436, 1_999)
