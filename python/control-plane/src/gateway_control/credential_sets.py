"""A key set as the node holds it, and the two messages that carry it (spec 5.2).

`load_state` reads one consistent view of a key set (one REPEATABLE READ transaction) and keeps only what a
node would hold: enabled consumers, their unexpired active credentials, revocation tombstones and the live
verifier keys as sealed rows plus their digests. A verifier key is opened for the message that carries it and
for nothing else, so the cached state holds none. A key set of kind `client_cert` holds certificate matches
instead of credentials, the revocations of fingerprints nobody registered, and no verifier key at all.

`full_message` and `delta_message` turn a state into protobuf. The delta is the coalesced change between two
generations: it lists what the changelog touched and takes each id's present state from the newest set, so
later operations on one id override earlier ones; it is refused (None) past 1,000 operations or 256 KiB, and
the caller sends the full set instead."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from uuid import UUID

from gateway_control import api_keys
from gateway_control.secret_keys import FileKeyWrap, KeyWrapError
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


@dataclass(frozen=True)
class StateCert:
    """A certificate match as the node holds it: `match_value` is the UTF-8 of a URI or DNS name, or the 32 hash bytes."""

    id: bytes
    match_kind: str  # san_uri, san_dns or spki_sha256
    match_value: bytes
    consumer: str
    expires_at: int


# The kind of a revoked fingerprint, in the order the digest lists them: certificates first.
DENIED_KINDS = ("cert_sha256", "spki_sha256")
_DENIED_TEXT = {"cert_sha256": "cert", "spki_sha256": "spki"}
_MATCH_KINDS = {"san_uri": pb.CERT_MATCH_SAN_URI, "san_dns": pb.CERT_MATCH_SAN_DNS, "spki_sha256": pb.CERT_MATCH_SPKI_SHA256}
_DENIED_KINDS = {"cert_sha256": pb.CERT_REVOKED_CERT_SHA256, "spki_sha256": pb.CERT_REVOKED_SPKI_SHA256}


@dataclass
class KeySetState:
    key_set: str
    epoch: int
    generation: int
    issued_at: int
    kind: str = store.KIND_API_KEY
    consumers: dict[str, StateConsumer] = field(default_factory=dict)
    credentials: dict[bytes, StateCredential] = field(default_factory=dict)
    tombstones: dict[bytes, int] = field(default_factory=dict)
    # A client certificate set: the matches, and the revoked fingerprints by (kind, 32 hash bytes) with their `until`.
    certs: dict[bytes, StateCert] = field(default_factory=dict)
    denied: dict[tuple[str, bytes], int] = field(default_factory=dict)
    sealed_keys: dict[int, store.SealedKey] = field(default_factory=dict)
    key_digests: dict[int, bytes] = field(default_factory=dict)
    # Active credentials of consumers that are disabled or deleted: a delta removes them by id.
    held_back: dict[str, list[bytes]] = field(default_factory=dict)
    digest: bytes = b""


def client_cert_set_digest(
    consumers: Iterable[StateConsumer],
    certs: Iterable[StateCert],
    tombstones: Mapping[bytes, int],
    denied: Mapping[tuple[str, bytes], int],
) -> bytes:
    """SHA-256 over the canonical text of a client certificate set, the rule the node applies to what it holds
    (`contracts/config/test-vectors/client-cert-set-v1.json`, read by both sides). Callers prune first. Lines, in
    order: `c` consumers by id, `e` entries by raw id with the match value in hex, `t` revoked entry ids by id, `r`
    revoked fingerprints (certificates, then keys, each by hash)."""
    lines = ["zaaf-client-cert-set-v1"]
    for c in sorted(consumers, key=lambda c: c.id.encode()):
        lines.append(f"c {c.id} {c.tenant} {api_keys.join_claims(c.scopes)} {api_keys.join_claims(c.roles)}")
    for e in sorted(certs, key=lambda e: e.id):
        lines.append(f"e {api_keys.lookup_text(e.id)} {e.match_kind} {e.match_value.hex()} {e.consumer} {e.expires_at}")
    for entry_id, until in sorted(tombstones.items()):
        lines.append(f"t {api_keys.lookup_text(entry_id)} {until}")
    for (kind, value), until in sorted(denied.items(), key=lambda item: (DENIED_KINDS.index(item[0][0]), item[0][1])):
        lines.append(f"r {_DENIED_TEXT[kind]} {value.hex()} {until}")
    return hashlib.sha256(("\n".join(lines) + "\n").encode()).digest()


def _digest(state: KeySetState) -> bytes:
    if state.kind == store.KIND_CLIENT_CERT:
        return client_cert_set_digest(state.consumers.values(), state.certs.values(), state.tombstones, state.denied)
    return api_keys.set_digest(
        [api_keys.DigestConsumer(c.id, c.tenant, c.scopes, c.roles) for c in state.consumers.values()],
        state.key_digests,
        [api_keys.DigestCredential(c.lookup_id, c.vk_version, c.mac, c.consumer, c.expires_at) for c in state.credentials.values()],
        state.tombstones,
    )


async def load_state(conn: Connection, key_wrap: FileKeyWrap | None, set_id: UUID, key_set: str, now: int) -> KeySetState | None:
    """None when the key set does not exist or is deleted. `now` is the issue time: what expired at or before it is pruned."""
    async with conn.transaction():
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        row = await store.get_key_set(conn, set_id, key_set)
        if row is None:
            return None
        state = KeySetState(key_set, await store.epoch_of(conn, set_id), row.generation, now, row.kind)
        for consumer in await store.list_consumers(conn, set_id, key_set):
            if not consumer.disabled:
                state.consumers[consumer.id] = StateConsumer(consumer.id, consumer.tenant, tuple(sorted(consumer.scopes)), tuple(sorted(consumer.roles)))
        if row.kind == store.KIND_CLIENT_CERT:
            await _load_certs(conn, state, set_id, key_set, now)
            state.digest = _digest(state)
            return state
        if key_wrap is None:
            raise KeyWrapError  # verifier keys cannot be opened here: the lane blocks the generation (KEY_UNAVAILABLE)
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


async def _load_certs(conn: Connection, state: KeySetState, set_id: UUID, key_set: str, now: int) -> None:
    cursor = await conn.execute(
        """SELECT id, consumer, match_kind, match_value, floor(extract(epoch FROM expires_at))::bigint AS expires, revoked_at IS NOT NULL AS revoked
           FROM cert_credentials WHERE set_id = %s AND key_set = %s AND floor(extract(epoch FROM expires_at)) > %s""",
        (set_id, key_set, now),
    )
    for r in await cursor.fetchall():
        entry_id = bytes(r["id"])
        if r["revoked"]:
            state.tombstones[entry_id] = int(r["expires"])
        elif r["consumer"] not in state.consumers:
            state.held_back.setdefault(r["consumer"], []).append(entry_id)
        else:
            value = bytes.fromhex(r["match_value"]) if r["match_kind"] == "spki_sha256" else r["match_value"].encode()
            state.certs[entry_id] = StateCert(entry_id, r["match_kind"], value, r["consumer"], int(r["expires"]))
    cursor = await conn.execute(
        """SELECT kind, value, floor(extract(epoch FROM until))::bigint AS until FROM cert_revocations
           WHERE set_id = %s AND key_set = %s AND floor(extract(epoch FROM until)) > %s""",
        (set_id, key_set, now),
    )
    for r in await cursor.fetchall():
        state.denied[(r["kind"], bytes.fromhex(r["value"]))] = int(r["until"])


def _consumer_message(c: StateConsumer) -> pb.CredentialConsumer:
    return pb.CredentialConsumer(id=c.id, tenant=c.tenant, scopes=list(c.scopes), roles=list(c.roles))


def _verifier_keys(state: KeySetState, key_wrap: FileKeyWrap | None, set_id: UUID, versions: list[int]) -> list[pb.VerifierKey]:
    if not versions:
        return []  # a client certificate set has none, and needs no key wrap
    if key_wrap is None:
        raise KeyWrapError
    return [
        pb.VerifierKey(vk_version=v, key=key_wrap.open(state.sealed_keys[v].sealed, aad=api_keys.verifier_key_aad(set_id, state.key_set, v)))
        for v in sorted(versions)
    ]


def _cert_entry(c: StateCert, **ownership: int | str) -> pb.CredentialEntry:
    return pb.CredentialEntry(
        lookup_id=c.id, match_kind=_MATCH_KINDS[c.match_kind], match_value=c.match_value, expires_at_unix=c.expires_at, **ownership
    )


def _denied_message(kind: str, value: bytes, until: int) -> pb.CredentialRevoked:
    return pb.CredentialRevoked(until_unix=until, revoked_kind=_DENIED_KINDS[kind], revoked_value=value)


def full_message(state: KeySetState, key_wrap: FileKeyWrap | None, set_id: UUID) -> pb.CredentialSet:
    ids = sorted(state.consumers, key=str.encode)
    index = {consumer: i for i, consumer in enumerate(ids)}
    if state.kind == store.KIND_CLIENT_CERT:
        message = pb.CredentialSet(
            key_set_id=state.key_set, kind=pb.CREDENTIAL_KIND_CLIENT_CERT, epoch=state.epoch, generation=state.generation,
            issued_at_unix=state.issued_at, content_sha256=state.digest,
            consumers=[_consumer_message(state.consumers[i]) for i in ids],
            credentials=[_cert_entry(c, consumer_index=index[c.consumer]) for c in sorted(state.certs.values(), key=lambda c: c.id)],
            revoked=[pb.CredentialRevoked(lookup_id=i, until_unix=u) for i, u in sorted(state.tombstones.items())]
            + [_denied_message(kind, value, until) for (kind, value), until in sorted(state.denied.items(), key=lambda d: (DENIED_KINDS.index(d[0][0]), d[0][1]))],
        )
    else:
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
    state: KeySetState, base_generation: int, changes: list[tuple[int, str, str]], key_wrap: FileKeyWrap | None, set_id: UUID
) -> pb.CredentialDelta | None:
    """The change from `base_generation` to `state.generation`; None when it is too big to be worth sending."""
    cert_set = state.kind == store.KIND_CLIENT_CERT
    consumers: set[str] = set()
    credentials: set[bytes] = set()
    fingerprints: set[tuple[str, bytes]] = set()
    versions: set[int] = set()
    for _, op, ref in changes:
        if op in ("upsert_consumer", "remove_consumer"):
            consumers.add(ref)
        elif op in ("upsert_credential", "remove_credential", "revoke", "upsert_cert_credential", "remove_cert_credential", "cert_revoke"):
            fingerprint = _fingerprint_of(ref) if op == "cert_revoke" else None
            if fingerprint is not None:
                fingerprints.add(fingerprint)
                continue
            found = api_keys.lookup_from_text(ref)
            if found is not None:
                credentials.add(found)
        elif ref.isdigit():
            versions.add(int(ref))
    upsert_consumers, remove_consumers = [], []
    owned = state.certs if cert_set else state.credentials
    for consumer in sorted(consumers):
        if consumer in state.consumers:
            upsert_consumers.append(_consumer_message(state.consumers[consumer]))
            credentials.update(i for i, c in owned.items() if c.consumer == consumer)
        else:
            remove_consumers.append(consumer)
            credentials.update(state.held_back.get(consumer, []))
    upsert, removed, revoked = [], [], []
    for lookup_id in sorted(credentials):
        if lookup_id in state.certs:
            upsert.append(_cert_entry(state.certs[lookup_id], consumer_id=state.certs[lookup_id].consumer))
        elif lookup_id in state.credentials:
            c = state.credentials[lookup_id]
            upsert.append(pb.CredentialEntry(lookup_id=c.lookup_id, vk_version=c.vk_version, mac=c.mac, consumer_id=c.consumer, expires_at_unix=c.expires_at))
        elif lookup_id in state.tombstones:
            revoked.append(pb.CredentialRevoked(lookup_id=lookup_id, until_unix=state.tombstones[lookup_id]))
        else:
            removed.append(lookup_id)
    revoked.extend(_denied_message(kind, value, state.denied[kind, value]) for kind, value in sorted(fingerprints, key=lambda f: (DENIED_KINDS.index(f[0]), f[1])) if (kind, value) in state.denied)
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


def _fingerprint_of(ref: str) -> tuple[str, bytes] | None:
    """`cert:<64 hex>` or `spki:<64 hex>`, the reference of a revoked fingerprint in the changelog."""
    prefix, _, digits = ref.partition(":")
    kind = {"cert": "cert_sha256", "spki": "spki_sha256"}.get(prefix)
    if kind is None or len(digits) != 64 or digits != digits.lower():
        return None
    try:
        return kind, bytes.fromhex(digits)
    except ValueError:
        return None
