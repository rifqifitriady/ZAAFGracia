"""The messages built from a key set: a full set and a delta, checked against a reference of the node's apply rule.

The reference below mirrors `Delta::apply_to` in gateway-policy. The property: for any two generations, the full set at the
older one plus the delta to the newer one gives the digest of the full set at the newer one."""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
from conftest import insert_set
from psycopg.rows import dict_row

from gateway_control import api_keys
from gateway_control.credential_sets import KeySetState, delta_message, full_message, load_state
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.store import credentials as store

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb

KEK = bytes(range(32))
WRAP = FileKeyWrap({"kek-test": KEK}, "kek-test")
KEY_SET = "partners"


class Node:
    """What a node holds: the set after `apply_full` and `apply_delta`."""

    def __init__(self) -> None:
        self.consumers: dict[str, api_keys.DigestConsumer] = {}
        self.credentials: dict[bytes, api_keys.DigestCredential] = {}
        self.tombstones: dict[bytes, int] = {}
        self.keys: dict[int, bytes] = {}
        self.generation = 0

    def prune(self, as_of: int) -> None:
        self.credentials = {k: c for k, c in self.credentials.items() if c.expires_at > as_of}
        self.tombstones = {k: u for k, u in self.tombstones.items() if u > as_of}

    def digest(self) -> bytes:
        return api_keys.set_digest(
            self.consumers.values(), {v: api_keys.key_digest(k) for v, k in self.keys.items()}, self.credentials.values(), self.tombstones
        )

    def apply_full(self, m: pb.CredentialSet) -> None:
        self.__init__()  # type: ignore[misc]
        for c in m.consumers:
            self.consumers[c.id] = api_keys.DigestConsumer(c.id, c.tenant, tuple(c.scopes), tuple(c.roles))
        ids = [c.id for c in m.consumers]
        for e in m.credentials:
            self.credentials[bytes(e.lookup_id)] = api_keys.DigestCredential(bytes(e.lookup_id), e.vk_version, bytes(e.mac), ids[e.consumer_index], e.expires_at_unix)
        self.tombstones = {bytes(r.lookup_id): r.until_unix for r in m.revoked}
        self.keys = {k.vk_version: bytes(k.key) for k in m.verifier_keys}
        self.prune(m.issued_at_unix)
        self.generation = m.generation

    def apply_delta(self, d: pb.CredentialDelta) -> None:
        assert d.base_generation == self.generation
        for lookup_id in d.removed_lookup_ids:
            self.credentials.pop(bytes(lookup_id), None)
        for r in d.revoked:
            self.credentials.pop(bytes(r.lookup_id), None)
            self.tombstones[bytes(r.lookup_id)] = r.until_unix
        for e in d.upserted_credentials:
            self.credentials[bytes(e.lookup_id)] = api_keys.DigestCredential(bytes(e.lookup_id), e.vk_version, bytes(e.mac), e.consumer_id, e.expires_at_unix)
        for consumer_id in d.removed_consumer_ids:
            self.consumers.pop(consumer_id, None)
        for c in d.upserted_consumers:
            self.consumers[c.id] = api_keys.DigestConsumer(c.id, c.tenant, tuple(c.scopes), tuple(c.roles))
        for k in d.added_verifier_keys:
            self.keys[k.vk_version] = bytes(k.key)
        for version in d.retired_vk_versions:
            self.keys.pop(version, None)
        self.prune(d.issued_at_unix)
        self.generation = d.generation


async def connect(dsn: str) -> psycopg.AsyncConnection[dict[str, Any]]:
    return await psycopg.AsyncConnection.connect(dsn, autocommit=True, row_factory=dict_row)


async def create_key_set(conn: psycopg.AsyncConnection[dict[str, Any]], set_id: UUID) -> None:
    async with conn.transaction():
        await store.create_key_set(conn, set_id, KEY_SET, 366, "test")
        await store.add_verifier_key(conn, set_id, KEY_SET, 1, WRAP.seal(bytes([1]) * 32, aad=api_keys.verifier_key_aad(set_id, KEY_SET, 1)))


async def step(conn: psycopg.AsyncConnection[dict[str, Any]], set_id: UUID, rng: random.Random, serial: list[int]) -> None:
    """One random change in its own transaction, written the way the API writes it."""
    async with conn.transaction():
        await conn.execute("SELECT 1 FROM key_sets WHERE set_id = %s AND id = %s FOR UPDATE", (set_id, KEY_SET))
        consumers = await store.list_consumers(conn, set_id, KEY_SET)
        credentials = await store.list_credentials(conn, set_id, KEY_SET)
        live = [c for c in credentials if c.revoked_at is None and c.expires_at > datetime.now(UTC)]
        choice = rng.choice(["consumer", "consumer", "credential", "credential", "credential", "revoke", "disable", "key", "retire"])
        if choice == "consumer" or not consumers:
            serial[0] += 1
            name = f"c{serial[0]}"
            await store.create_consumer(conn, set_id, KEY_SET, name, "default", None, [f"scope-{serial[0] % 3}"], ["r"] if serial[0] % 2 else [], "test")
            ops = [("upsert_consumer", name)]
        elif choice == "credential":
            consumer = rng.choice([c for c in consumers if not c.disabled] or consumers)
            keys = [k for k in await store.verifier_keys(conn, set_id, KEY_SET) if k.retired_at is None]
            new = api_keys.generate()
            key = WRAP.open(keys[-1].sealed, aad=api_keys.verifier_key_aad(set_id, KEY_SET, keys[-1].vk_version))
            expires = datetime.now(UTC) + timedelta(days=rng.randint(1, 30))
            await store.insert_credential(conn, set_id, KEY_SET, new.lookup_id, consumer.id, keys[-1].vk_version, api_keys.mac(key, new.lookup_id, new.secret), None, "test", expires)
            ops = [("upsert_credential", api_keys.lookup_text(new.lookup_id))]
        elif choice == "revoke" and live:
            target = rng.choice(live)
            await store.revoke_credential(conn, set_id, KEY_SET, target.lookup_id, "test")
            ops = [("revoke", api_keys.lookup_text(target.lookup_id))]
        elif choice == "disable":
            consumer = rng.choice(consumers)
            await store.update_consumer(conn, set_id, KEY_SET, consumer.id, consumer.version, consumer.tenant, consumer.description, consumer.scopes, consumer.roles, not consumer.disabled)
            ops = [("upsert_consumer", consumer.id)]
        elif choice == "key":
            keys = await store.verifier_keys(conn, set_id, KEY_SET)
            version = keys[-1].vk_version + 1
            await store.add_verifier_key(conn, set_id, KEY_SET, version, WRAP.seal(bytes([version]) * 32, aad=api_keys.verifier_key_aad(set_id, KEY_SET, version)))
            ops = [("vk_add", str(version))]
        else:
            keys = [k for k in await store.verifier_keys(conn, set_id, KEY_SET) if k.retired_at is None]
            unused = [k for k in keys[:-1] if not await store.key_in_use(conn, set_id, KEY_SET, k.vk_version)]
            if not unused:
                return
            await store.retire_verifier_key(conn, set_id, KEY_SET, unused[0].vk_version)
            ops = [("vk_retire", str(unused[0].vk_version))]
        await store.commit_change(conn, set_id, KEY_SET, ops)


async def snapshot(conn: psycopg.AsyncConnection[dict[str, Any]], set_id: UUID) -> KeySetState:
    state = await load_state(conn, WRAP, set_id, KEY_SET, int(datetime.now(UTC).timestamp()))
    assert state is not None
    return state


def test_a_full_set_gives_the_digest_the_state_has(database: str) -> None:
    set_id = UUID(insert_set(database, "full"))

    async def scenario() -> None:
        conn = await connect(database)
        try:
            await create_key_set(conn, set_id)
            rng, serial = random.Random(3), [0]
            for _ in range(25):
                await step(conn, set_id, rng, serial)
            state = await snapshot(conn, set_id)
            node = Node()
            node.apply_full(full_message(state, WRAP, set_id))
            assert node.digest() == state.digest and node.generation == state.generation
            assert state.generation > 5 and len(state.consumers) > 0
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_any_delta_applied_to_its_base_gives_the_newer_set(database: str) -> None:
    set_id = UUID(insert_set(database, "delta"))

    async def scenario() -> int:
        conn = await connect(database)
        checked = 0
        try:
            await create_key_set(conn, set_id)
            rng, serial = random.Random(11), [0]
            states: dict[int, KeySetState] = {}
            for _ in range(40):
                await step(conn, set_id, rng, serial)
                state = await snapshot(conn, set_id)
                states[state.generation] = state
            newest = max(states)
            for base in sorted(states)[:-1]:
                changes = await store.changes_between(conn, set_id, KEY_SET, base, newest)
                target = states[newest]
                delta = delta_message(target, base, changes, WRAP, set_id)
                assert delta is not None
                node = Node()
                node.apply_full(full_message(states[base], WRAP, set_id))
                node.apply_delta(delta)
                assert node.digest() == target.digest, f"base {base}"
                checked += 1
        finally:
            await conn.close()
        return checked

    assert asyncio.run(scenario()) >= 5


def test_a_disabled_consumer_and_its_credentials_leave_the_set_and_return(database: str) -> None:
    set_id = UUID(insert_set(database, "disable"))

    async def scenario() -> None:
        conn = await connect(database)
        try:
            await create_key_set(conn, set_id)
            async with conn.transaction():
                await store.create_consumer(conn, set_id, KEY_SET, "acme", "default", None, ["a"], [], "test")
                new = api_keys.generate()
                await store.insert_credential(conn, set_id, KEY_SET, new.lookup_id, "acme", 1, bytes(32), None, "test", datetime.now(UTC) + timedelta(days=5))
                await store.commit_change(conn, set_id, KEY_SET, [("upsert_consumer", "acme"), ("upsert_credential", api_keys.lookup_text(new.lookup_id))])
            before = await snapshot(conn, set_id)
            assert len(before.credentials) == 1
            consumer = (await store.list_consumers(conn, set_id, KEY_SET))[0]
            async with conn.transaction():
                await store.update_consumer(conn, set_id, KEY_SET, "acme", consumer.version, "default", None, ["a"], [], True)
                await store.commit_change(conn, set_id, KEY_SET, [("upsert_consumer", "acme")])
            off = await snapshot(conn, set_id)
            assert off.credentials == {} and off.consumers == {} and len(off.held_back["acme"]) == 1
            node = Node()
            node.apply_full(full_message(before, WRAP, set_id))
            node.apply_delta(delta_message(off, before.generation, await store.changes_between(conn, set_id, KEY_SET, before.generation, off.generation), WRAP, set_id))  # type: ignore[arg-type]
            assert node.credentials == {} and node.consumers == {}
            async with conn.transaction():
                await store.update_consumer(conn, set_id, KEY_SET, "acme", consumer.version + 1, "default", None, ["a"], [], False)
                await store.commit_change(conn, set_id, KEY_SET, [("upsert_consumer", "acme")])
            on = await snapshot(conn, set_id)
            node.apply_delta(delta_message(on, off.generation, await store.changes_between(conn, set_id, KEY_SET, off.generation, on.generation), WRAP, set_id))  # type: ignore[arg-type]
            assert node.digest() == on.digest and len(node.credentials) == 1
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_an_oversized_delta_is_refused_so_a_full_set_is_sent(database: str) -> None:
    set_id = UUID(insert_set(database, "big"))

    async def scenario() -> None:
        conn = await connect(database)
        try:
            await create_key_set(conn, set_id)
            state = await snapshot(conn, set_id)
            many = [(2, "upsert_consumer", f"c{i}") for i in range(1_001)]
            state.consumers.update({f"c{i}": __import__("gateway_control.credential_sets", fromlist=["StateConsumer"]).StateConsumer(f"c{i}", "default", (), ()) for i in range(1_001)})
            assert delta_message(state, 1, many, WRAP, set_id) is None
        finally:
            await conn.close()

    asyncio.run(scenario())
