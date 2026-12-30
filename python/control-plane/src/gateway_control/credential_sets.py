"""A key set as the node holds it, and the two messages that carry it (spec 5.2).

`load_state` reads one consistent view of a key set (one REPEATABLE READ transaction) and keeps only what a
node would hold: enabled consumers, their unexpired active credentials, revocation tombstones and the live
verifier keys as sealed rows plus their digests. A verifier key is opened for the message that carries it and
for nothing else, so the cached state holds none.

`full_message` and `delta_message` turn a state into protobuf. The delta is the coalesced change between two
generations: it lists what the changelog touched and takes each id's present state from the newest set, so
later operations on one id override earlier ones; it is refused (None) past 1,000 operations or 256 KiB, and
the caller sends the full set instead."""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from gateway_control import api_keys
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.store import credentials as store
from gateway_control.store.pool import Connection

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb

MAX_DELTA_OPERATIONS = 1_000
MAX_DELTA_BYTES = 256 * 1024
MAX_MESSAGE_BYTES = store.MAX_SET_BYTES


class SetTooLarge(Exception):
    """The set would pass the size one message may have; nothing is sent for it."""


@dataclass(frozen=True)
class StateConsumer:
    id: str
    tenant: str
    scopes: tuple[str, ...]
    roles: tuple[str, ...]


@dataclass(frozen=True)
class StateCredential:
    lookup_id: bytes
    vk_version: int
    mac: bytes
    consumer: str
    expires_at: int


@dataclass
class KeySetState:
    key_set: str
    epoch: int
    generation: int
    issued_at: int
    consumers: dict[str, StateConsumer] = field(default_factory=dict)
    credentials: dict[bytes, StateCredential] = field(default_factory=dict)
    tombstones: dict[bytes, int] = field(default_factory=dict)
    sealed_keys: dict[int, store.SealedKey] = field(default_factory=dict)
    key_digests: dict[int, bytes] = field(default_factory=dict)
    # Active credentials of consumers that are disabled or deleted: a delta removes them by id.
    held_back: dict[str, list[bytes]] = field(default_factory=dict)
    digest: bytes = b""


def _digest(state: KeySetState) -> bytes:
    return api_keys.set_digest(
        [api_keys.DigestConsumer(c.id, c.tenant, c.scopes, c.roles) for c in state.consumers.values()],
        state.key_digests,
        [api_keys.DigestCredential(c.lookup_id, c.vk_version, c.mac, c.consumer, c.expires_at) for c in state.credentials.values()],
        state.tombstones,
    )


async def load_state(conn: Connection, key_wrap: FileKeyWrap, set_id: UUID, key_set: str, now: int) -> KeySetState | None:
    """None when the key set does not exist or is deleted. `now` is the issue time: what expired at or before it is pruned."""
    async with conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        row = await store.get_key_set(conn, set_id, key_set)
        if row is None:
            return None
        state = KeySetState(key_set, await store.epoch_of(conn, set_id), row.generation, now)
        for consumer in await store.list_consumers(conn, set_id, key_set):
            if not consumer.disabled:
                state.consumers[consumer.id] = StateConsumer(consumer.id, consumer.tenant, tuple(sorted(consumer.scopes)), tuple(sorted(consumer.roles)))
        keys = {k.vk_version: k for k in await store.verifier_keys(conn, set_id, key_set) if k.retired_at is None}
        for version, sealed in keys.items():
            plain = key_wrap.open(sealed.sealed, aad=api_keys.verifier_key_aad(set_id, key_set, version))
            state.sealed_keys[version], state.key_digests[version] = sealed, api_keys.key_digest(plain)
            del plain
        cursor = await conn.execute(
            """SELECT lookup_id, consumer, vk_version, mac, floor(extract(epoch FROM expires_at))::bigint AS expires, revoked_at IS NOT NULL AS revoked
               FROM credentials WHERE set_id = %s AND key_set = %s AND floor(extract(epoch FROM expires_at)) > %s""",
            (set_id, key_set, now),
        )
        for r in await cursor.fetchall():
            lookup_id = bytes(r["lookup_id"])
            if r["revoked"]:
                state.tombstones[lookup_id] = int(r["expires"])
            elif r["consumer"] not in state.consumers:
                state.held_back.setdefault(r["consumer"], []).append(lookup_id)
            elif r["vk_version"] in keys:
                state.credentials[lookup_id] = StateCredential(lookup_id, r["vk_version"], bytes(r["mac"]), r["consumer"], int(r["expires"]))
    state.digest = _digest(state)
    return state


def _consumer_message(c: StateConsumer) -> pb.CredentialConsumer:
    return pb.CredentialConsumer(id=c.id, tenant=c.tenant, scopes=list(c.scopes), roles=list(c.roles))


def _verifier_keys(state: KeySetState, key_wrap: FileKeyWrap, set_id: UUID, versions: list[int]) -> list[pb.VerifierKey]:
    return [
        pb.VerifierKey(vk_version=v, key=key_wrap.open(state.sealed_keys[v].sealed, aad=api_keys.verifier_key_aad(set_id, state.key_set, v)))
        for v in sorted(versions)
    ]


def full_message(state: KeySetState, key_wrap: FileKeyWrap, set_id: UUID) -> pb.CredentialSet:
    ids = sorted(state.consumers, key=str.encode)
    index = {consumer: i for i, consumer in enumerate(ids)}
    message = pb.CredentialSet(
        key_set_id=state.key_set, kind=pb.CREDENTIAL_KIND_API_KEY, epoch=state.epoch, generation=state.generation,
        issued_at_unix=state.issued_at, content_sha256=state.digest,
        consumers=[_consumer_message(state.consumers[i]) for i in ids],
        credentials=[
            pb.CredentialEntry(lookup_id=c.lookup_id, vk_version=c.vk_version, mac=c.mac, consumer_index=index[c.consumer], expires_at_unix=c.expires_at)
            for c in sorted(state.credentials.values(), key=lambda c: c.lookup_id)
        ],
        revoked=[pb.CredentialRevoked(lookup_id=i, until_unix=u) for i, u in sorted(state.tombstones.items())],
        verifier_keys=_verifier_keys(state, key_wrap, set_id, list(state.sealed_keys)),
    )
    if message.ByteSize() > MAX_MESSAGE_BYTES:
        raise SetTooLarge
    return message


def delta_message(
    state: KeySetState, base_generation: int, changes: list[tuple[int, str, str]], key_wrap: FileKeyWrap, set_id: UUID
) -> pb.CredentialDelta | None:
    """The change from `base_generation` to `state.generation`; None when it is too big to be worth sending."""
    consumers: set[str] = set()
    credentials: set[bytes] = set()
    versions: set[int] = set()
    for _, op, ref in changes:
        if op in ("upsert_consumer", "remove_consumer"):
            consumers.add(ref)
        elif op in ("upsert_credential", "remove_credential", "revoke"):
            found = api_keys.lookup_from_text(ref)
            if found is not None:
                credentials.add(found)
        elif ref.isdigit():
            versions.add(int(ref))
    upsert_consumers, remove_consumers = [], []
    for consumer in sorted(consumers):
        if consumer in state.consumers:
            upsert_consumers.append(_consumer_message(state.consumers[consumer]))
            credentials.update(c.lookup_id for c in state.credentials.values() if c.consumer == consumer)
        else:
            remove_consumers.append(consumer)
            credentials.update(state.held_back.get(consumer, []))
    upsert, removed, revoked = [], [], []
    for lookup_id in sorted(credentials):
        if lookup_id in state.credentials:
            c = state.credentials[lookup_id]
            upsert.append(pb.CredentialEntry(lookup_id=c.lookup_id, vk_version=c.vk_version, mac=c.mac, consumer_id=c.consumer, expires_at_unix=c.expires_at))
        elif lookup_id in state.tombstones:
            revoked.append(pb.CredentialRevoked(lookup_id=lookup_id, until_unix=state.tombstones[lookup_id]))
        else:
            removed.append(lookup_id)
    added = [v for v in versions if v in state.sealed_keys]
    retired = sorted(v for v in versions if v not in state.sealed_keys)
    operations = len(upsert_consumers) + len(remove_consumers) + len(upsert) + len(removed) + len(revoked) + len(added) + len(retired)
    if operations > MAX_DELTA_OPERATIONS:
        return None
    message = pb.CredentialDelta(
        key_set_id=state.key_set, epoch=state.epoch, base_generation=base_generation, generation=state.generation,
        issued_at_unix=state.issued_at, result_sha256=state.digest, upserted_consumers=upsert_consumers,
        removed_consumer_ids=remove_consumers, upserted_credentials=upsert, removed_lookup_ids=removed, revoked=revoked,
        added_verifier_keys=_verifier_keys(state, key_wrap, set_id, added), retired_vk_versions=retired,
    )
    return message if message.ByteSize() <= MAX_DELTA_BYTES else None
