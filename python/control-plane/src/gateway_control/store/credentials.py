"""Key sets, verifier keys, consumers, credentials, certificate matches and revocations (E2 spec 10.2). Values are
verifiers and sealed keys; the secret half of an API key never reaches this module, and a certificate match has no
secret half. Call inside a transaction.

Every change goes through `commit_change`: it bumps the key set's generation, writes the changelog rows and sends
the notification, so a change, its generation and its delta source are one atomic fact."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.secret_keys import Sealed
from gateway_control.store.pool import Connection

CHANNEL = "gateway_control_credentials"
MAX_CONSUMERS = 1_000
MAX_ACTIVE_PER_CONSUMER = 10
MAX_KEY_VERSIONS = 8
MAX_KEY_SETS_PER_SET = 16  # the cap on declared key sets per stream (spec 5.2)
MAX_SET_BYTES = 1_887_436  # 1.8 MiB, the size the control plane refuses to pass (spec 5.2)
CHANGE_WINDOW = 5_000  # generations of changelog kept per key set
KIND_API_KEY = "api_key"
KIND_CLIENT_CERT = "client_cert"
# What a certificate set takes of a message, rounded up as the API key arithmetic is (spec 5.2): an entry is its match
# value plus the id, the match kind, the expiry and the consumer index; a revoked entry is the id and its time; a revoked
# fingerprint is the kind, the 32 hash bytes and the time.
CERT_ENTRY_OVERHEAD = 64
CERT_TOMBSTONE_BYTES = 48
CERT_REVOCATION_BYTES = 96


@dataclass(frozen=True)
class KeySetRow:
    set_id: UUID
    id: str
    kind: str
    max_lifetime_days: int
    generation: int
    created_by: str
    created_at: datetime
    deleted_at: datetime | None


@dataclass(frozen=True)
class ConsumerRow:
    set_id: UUID
    key_set: str
    id: str
    tenant: str
    description: str | None
    scopes: list[str]
    roles: list[str]
    disabled: bool
    deleted_at: datetime | None
    version: int
    created_by: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class CredentialRow:
    set_id: UUID
    key_set: str
    lookup_id: bytes
    consumer: str
    vk_version: int
    mac: bytes
    description: str | None
    created_by: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    revoked_by: str | None
    replaced_by: bytes | None


@dataclass(frozen=True)
class CertCredentialRow:
    set_id: UUID
    key_set: str
    id: bytes
    consumer: str
    match_kind: str
    match_value: str
    description: str | None
    created_by: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    revoked_by: str | None
    replaced_by: bytes | None


@dataclass(frozen=True)
class CertRevocationRow:
    set_id: UUID
    key_set: str
    kind: str
    value: str
    until: datetime
    created_by: str
    created_at: datetime


@dataclass(frozen=True)
class SealedKey:
    vk_version: int
    sealed: Sealed
    created_at: datetime
    retired_at: datetime | None


_KEY_SET = "set_id, id, kind, max_lifetime_days, generation, created_by, created_at, deleted_at"
_CONSUMER = "set_id, key_set, id, tenant, description, scopes, roles, disabled, deleted_at, version, created_by, created_at, updated_at"
_CREDENTIAL = "set_id, key_set, lookup_id, consumer, vk_version, mac, description, created_by, created_at, expires_at, revoked_at, revoked_by, replaced_by"
_CERT_CREDENTIAL = "set_id, key_set, id, consumer, match_kind, match_value, description, created_by, created_at, expires_at, revoked_at, revoked_by, replaced_by"
_CERT_REVOCATION = "set_id, key_set, kind, value, until, created_by, created_at"


# ---- key sets --------------------------------------------------------------------------------------------------


async def create_key_set(
    conn: Connection, set_id: UUID, key_set: str, max_lifetime_days: int, actor: str, kind: str = KIND_API_KEY
) -> KeySetRow:
    """Raises psycopg.errors.UniqueViolation when the id was ever used in the set (an id is never reused)."""
    cursor = await conn.execute(
        f"INSERT INTO key_sets (set_id, id, kind, max_lifetime_days, created_by) VALUES (%s, %s, %s, %s, %s) RETURNING {_KEY_SET}",
        (set_id, key_set, kind, max_lifetime_days, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return KeySetRow(**row)


async def get_key_set(conn: Connection, set_id: UUID, key_set: str, *, lock: bool = False) -> KeySetRow | None:
    """A live key set (not deleted). `lock` takes the row lock that serialises every change of the set. It is
    FOR NO KEY UPDATE, the strength the credential cap trigger takes as well: it excludes every other change but
    not the foreign-key checks of a node's status row. A transaction that touches consumers or credentials takes
    this lock before any of their rows, so two of them never wait for each other."""
    cursor = await conn.execute(
        f"SELECT {_KEY_SET} FROM key_sets WHERE set_id = %s AND id = %s AND deleted_at IS NULL" + (" FOR NO KEY UPDATE" if lock else ""),
        (set_id, key_set),
    )
    row = await cursor.fetchone()
    return KeySetRow(**row) if row else None


async def list_key_sets(conn: Connection, set_id: UUID) -> list[KeySetRow]:
    cursor = await conn.execute(f'SELECT {_KEY_SET} FROM key_sets WHERE set_id = %s AND deleted_at IS NULL ORDER BY id COLLATE "C"', (set_id,))
    return [KeySetRow(**row) for row in await cursor.fetchall()]


async def count_key_sets(conn: Connection, set_id: UUID) -> int:
    cursor = await conn.execute("SELECT count(*) AS n FROM key_sets WHERE set_id = %s AND deleted_at IS NULL", (set_id,))
    row = await cursor.fetchone()
    assert row is not None
    return int(row["n"])


async def mark_deleted(conn: Connection, set_id: UUID, key_set: str) -> None:
    await conn.execute("UPDATE key_sets SET deleted_at = now() WHERE set_id = %s AND id = %s", (set_id, key_set))


async def epoch_of(conn: Connection, set_id: UUID) -> int:
    cursor = await conn.execute("SELECT epoch FROM set_epochs WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None
    return int(row["epoch"])


async def commit_change(conn: Connection, set_id: UUID, key_set: str, operations: list[tuple[str, str]]) -> int:
    """The generation after the change. The caller holds the key set row (`get_key_set(lock=True)`), so two
    changes never take the same generation. The changelog is pruned to its window in the same transaction, so a key
    set that no node ever reads cannot outgrow it."""
    cursor = await conn.execute(
        "UPDATE key_sets SET generation = generation + 1 WHERE set_id = %s AND id = %s RETURNING generation", (set_id, key_set)
    )
    row = await cursor.fetchone()
    assert row is not None
    generation = int(row["generation"])
    for seq, (op, ref) in enumerate(operations):
        await conn.execute(
            "INSERT INTO credential_changes (set_id, key_set, generation, seq, op, ref) VALUES (%s, %s, %s, %s, %s, %s)",
            (set_id, key_set, generation, seq, op, ref),
        )
    await prune_changes(conn, set_id, key_set, generation)
    await conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, str(set_id)))
    return generation


async def estimated_bytes(conn: Connection, set_id: UUID, key_set: str) -> int:
    """A cap on the serialized size of the key set's full message, from counts (the arithmetic of spec 5.2, rounded
    up): 128 bytes per credential or tombstone, 96 plus the claim bytes plus 8 per claim per consumer, 64 per key. A
    certificate set counts each entry by the length of its match value plus a fixed overhead, a revoked entry and a
    revoked fingerprint by their own constants."""
    cursor = await conn.execute(
        """SELECT
             (SELECT count(*) FROM credentials WHERE set_id = %(s)s AND key_set = %(k)s AND expires_at > now()) AS creds,
             (SELECT coalesce(sum(96 + octet_length(array_to_string(scopes, '')) + octet_length(array_to_string(roles, ''))
                                  + 8 * (cardinality(scopes) + cardinality(roles))), 0)
                FROM consumers WHERE set_id = %(s)s AND key_set = %(k)s AND NOT disabled AND deleted_at IS NULL) AS consumers,
             (SELECT count(*) FROM verifier_keys WHERE set_id = %(s)s AND key_set = %(k)s AND retired_at IS NULL) AS keys,
             (SELECT coalesce(sum(%(entry)s + octet_length(match_value)), 0) FROM cert_credentials
                WHERE set_id = %(s)s AND key_set = %(k)s AND expires_at > now() AND revoked_at IS NULL) AS cert_entries,
             (SELECT count(*) FROM cert_credentials
                WHERE set_id = %(s)s AND key_set = %(k)s AND expires_at > now() AND revoked_at IS NOT NULL) AS cert_tombstones,
             (SELECT count(*) FROM cert_revocations WHERE set_id = %(s)s AND key_set = %(k)s AND until > now()) AS cert_revocations""",
        {"s": set_id, "k": key_set, "entry": CERT_ENTRY_OVERHEAD},
    )
    row = await cursor.fetchone()
    assert row is not None
    return (
        int(row["creds"]) * 128 + int(row["consumers"]) + int(row["keys"]) * 64
        + int(row["cert_entries"]) + int(row["cert_tombstones"]) * CERT_TOMBSTONE_BYTES + int(row["cert_revocations"]) * CERT_REVOCATION_BYTES
    )


async def prune_changes(conn: Connection, set_id: UUID, key_set: str, generation: int) -> int:
    cursor = await conn.execute(
        "DELETE FROM credential_changes WHERE set_id = %s AND key_set = %s AND generation <= %s", (set_id, key_set, generation - CHANGE_WINDOW)
    )
    return cursor.rowcount


async def changes_between(conn: Connection, set_id: UUID, key_set: str, base: int, target: int) -> list[tuple[int, str, str]]:
    """(generation, op, ref) for generations in (base, target], oldest first."""
    cursor = await conn.execute(
        """SELECT generation, op, ref FROM credential_changes WHERE set_id = %s AND key_set = %s AND generation > %s AND generation <= %s
           ORDER BY generation, seq""",
        (set_id, key_set, base, target),
    )
    return [(int(r["generation"]), r["op"], r["ref"]) for r in await cursor.fetchall()]


# ---- verifier keys ---------------------------------------------------------------------------------------------


async def add_verifier_key(conn: Connection, set_id: UUID, key_set: str, version: int, sealed: Sealed) -> None:
    await conn.execute(
        """INSERT INTO verifier_keys (set_id, key_set, vk_version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (set_id, key_set, version, sealed.ciphertext, sealed.nonce, sealed.wrapped_key, sealed.wrap_nonce, sealed.kek_id),
    )


async def verifier_keys(conn: Connection, set_id: UUID, key_set: str) -> list[SealedKey]:
    cursor = await conn.execute(
        """SELECT vk_version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_at, retired_at FROM verifier_keys
           WHERE set_id = %s AND key_set = %s ORDER BY vk_version""",
        (set_id, key_set),
    )
    return [
        SealedKey(
            r["vk_version"],
            Sealed(bytes(r["ciphertext"]), bytes(r["nonce"]), bytes(r["wrapped_key"]), bytes(r["wrap_nonce"]), r["kek_id"]),
            r["created_at"],
            r["retired_at"],
        )
        for r in await cursor.fetchall()
    ]


async def retire_verifier_key(conn: Connection, set_id: UUID, key_set: str, version: int) -> None:
    await conn.execute(
        "UPDATE verifier_keys SET retired_at = now() WHERE set_id = %s AND key_set = %s AND vk_version = %s AND retired_at IS NULL",
        (set_id, key_set, version),
    )


async def key_in_use(conn: Connection, set_id: UUID, key_set: str, version: int) -> bool:
    """An unexpired, unrevoked credential still verifies under this version."""
    cursor = await conn.execute(
        """SELECT EXISTS (SELECT 1 FROM credentials WHERE set_id = %s AND key_set = %s AND vk_version = %s
                          AND revoked_at IS NULL AND expires_at > now()) AS used""",
        (set_id, key_set, version),
    )
    row = await cursor.fetchone()
    assert row is not None
    return bool(row["used"])


async def revoke_dependants(conn: Connection, set_id: UUID, key_set: str, version: int, actor: str) -> list[bytes]:
    """Revokes every unexpired, unrevoked credential that verifies under `version` and returns their lookup ids."""
    cursor = await conn.execute(
        """UPDATE credentials SET revoked_at = now(), revoked_by = %s WHERE set_id = %s AND key_set = %s AND vk_version = %s
           AND revoked_at IS NULL AND expires_at > now() RETURNING lookup_id""",
        (actor, set_id, key_set, version),
    )
    return sorted(bytes(row["lookup_id"]) for row in await cursor.fetchall())


# ---- consumers -------------------------------------------------------------------------------------------------


async def create_consumer(
    conn: Connection, set_id: UUID, key_set: str, consumer_id: str, tenant: str, description: str | None,
    scopes: list[str], roles: list[str], actor: str, *, disabled: bool = False,
) -> ConsumerRow:
    """Raises psycopg.errors.UniqueViolation when the id was ever used in the key set."""
    cursor = await conn.execute(
        f"""INSERT INTO consumers (set_id, key_set, id, tenant, description, scopes, roles, disabled, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_CONSUMER}""",
        (set_id, key_set, consumer_id, tenant, description, sorted(scopes), sorted(roles), disabled, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return ConsumerRow(**row)


async def get_consumer(conn: Connection, set_id: UUID, key_set: str, consumer_id: str, *, lock: bool = False) -> ConsumerRow | None:
    cursor = await conn.execute(
        f"SELECT {_CONSUMER} FROM consumers WHERE set_id = %s AND key_set = %s AND id = %s AND deleted_at IS NULL" + (" FOR NO KEY UPDATE" if lock else ""),
        (set_id, key_set, consumer_id),
    )
    row = await cursor.fetchone()
    return ConsumerRow(**row) if row else None


async def list_consumers(conn: Connection, set_id: UUID, key_set: str) -> list[ConsumerRow]:
    cursor = await conn.execute(
        f'SELECT {_CONSUMER} FROM consumers WHERE set_id = %s AND key_set = %s AND deleted_at IS NULL ORDER BY id COLLATE "C"', (set_id, key_set)
    )
    return [ConsumerRow(**row) for row in await cursor.fetchall()]


async def count_consumers(conn: Connection, set_id: UUID, key_set: str) -> int:
    cursor = await conn.execute("SELECT count(*) AS n FROM consumers WHERE set_id = %s AND key_set = %s AND deleted_at IS NULL", (set_id, key_set))
    row = await cursor.fetchone()
    assert row is not None
    return int(row["n"])


async def update_consumer(
    conn: Connection, set_id: UUID, key_set: str, consumer_id: str, expected_version: int, tenant: str, description: str | None,
    scopes: list[str], roles: list[str], disabled: bool,
) -> ConsumerRow | None:
    """None when the version is not the expected one (the caller answers 412)."""
    cursor = await conn.execute(
        f"""UPDATE consumers SET tenant = %s, description = %s, scopes = %s, roles = %s, disabled = %s,
                   version = version + 1, updated_at = now()
            WHERE set_id = %s AND key_set = %s AND id = %s AND deleted_at IS NULL AND version = %s RETURNING {_CONSUMER}""",
        (tenant, description, sorted(scopes), sorted(roles), disabled, set_id, key_set, consumer_id, expected_version),
    )
    row = await cursor.fetchone()
    return ConsumerRow(**row) if row else None


async def mark_consumer_deleted(conn: Connection, set_id: UUID, key_set: str, consumer_id: str) -> None:
    await conn.execute(
        "UPDATE consumers SET deleted_at = now(), disabled = true, version = version + 1, updated_at = now() WHERE set_id = %s AND key_set = %s AND id = %s",
        (set_id, key_set, consumer_id),
    )


# ---- credentials -----------------------------------------------------------------------------------------------


async def insert_credential(
    conn: Connection, set_id: UUID, key_set: str, lookup_id: bytes, consumer: str, vk_version: int, mac: bytes,
    description: str | None, actor: str, expires_at: datetime,
) -> CredentialRow:
    cursor = await conn.execute(
        f"""INSERT INTO credentials (set_id, key_set, lookup_id, consumer, vk_version, mac, description, created_by, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_CREDENTIAL}""",
        (set_id, key_set, lookup_id, consumer, vk_version, mac, description, actor, expires_at),
    )
    row = await cursor.fetchone()
    assert row is not None
    return CredentialRow(**row)


async def get_credential(conn: Connection, set_id: UUID, key_set: str, lookup_id: bytes) -> CredentialRow | None:
    cursor = await conn.execute(
        f"SELECT {_CREDENTIAL} FROM credentials WHERE set_id = %s AND key_set = %s AND lookup_id = %s FOR NO KEY UPDATE", (set_id, key_set, lookup_id)
    )
    row = await cursor.fetchone()
    return CredentialRow(**row) if row else None


async def list_credentials(conn: Connection, set_id: UUID, key_set: str, *, consumer: str | None = None) -> list[CredentialRow]:
    cursor = await conn.execute(
        f"""SELECT {_CREDENTIAL} FROM credentials WHERE set_id = %s AND key_set = %s AND (%s::text IS NULL OR consumer = %s)
            ORDER BY created_at, lookup_id""",
        (set_id, key_set, consumer, consumer),
    )
    return [CredentialRow(**row) for row in await cursor.fetchall()]


async def active_count(conn: Connection, set_id: UUID, key_set: str, consumer: str) -> int:
    """The unrevoked, unexpired credentials of the consumer: API keys and certificate matches (a set holds one kind)."""
    cursor = await conn.execute(
        """SELECT (SELECT count(*) FROM credentials WHERE set_id = %(s)s AND key_set = %(k)s AND consumer = %(c)s
                    AND revoked_at IS NULL AND expires_at > now())
                + (SELECT count(*) FROM cert_credentials WHERE set_id = %(s)s AND key_set = %(k)s AND consumer = %(c)s
                    AND revoked_at IS NULL AND expires_at > now()) AS n""",
        {"s": set_id, "k": key_set, "c": consumer},
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row["n"])


async def shorten_expiry(conn: Connection, set_id: UUID, key_set: str, lookup_id: bytes, expires_at: datetime, replaced_by: bytes) -> None:
    await conn.execute(
        "UPDATE credentials SET expires_at = least(expires_at, %s), replaced_by = %s WHERE set_id = %s AND key_set = %s AND lookup_id = %s",
        (expires_at, replaced_by, set_id, key_set, lookup_id),
    )


async def revoke_credential(conn: Connection, set_id: UUID, key_set: str, lookup_id: bytes, actor: str) -> None:
    await conn.execute(
        "UPDATE credentials SET revoked_at = now(), revoked_by = %s WHERE set_id = %s AND key_set = %s AND lookup_id = %s AND revoked_at IS NULL",
        (actor, set_id, key_set, lookup_id),
    )


# ---- certificate matches and revocations ----------------------------------------------------------------------------


async def insert_cert_credential(
    conn: Connection, set_id: UUID, key_set: str, cert_id: bytes, consumer: str, match_kind: str, match_value: str,
    description: str | None, actor: str, expires_at: datetime,
) -> CertCredentialRow:
    """Raises psycopg.errors.CheckViolation (`credential_set_full`, `credential_limit`) at the caps of the table."""
    cursor = await conn.execute(
        f"""INSERT INTO cert_credentials (set_id, key_set, id, consumer, match_kind, match_value, description, created_by, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_CERT_CREDENTIAL}""",
        (set_id, key_set, cert_id, consumer, match_kind, match_value, description, actor, expires_at),
    )
    row = await cursor.fetchone()
    assert row is not None
    return CertCredentialRow(**row)


async def get_cert_credential(conn: Connection, set_id: UUID, key_set: str, cert_id: bytes) -> CertCredentialRow | None:
    cursor = await conn.execute(
        f"SELECT {_CERT_CREDENTIAL} FROM cert_credentials WHERE set_id = %s AND key_set = %s AND id = %s FOR NO KEY UPDATE", (set_id, key_set, cert_id)
    )
    row = await cursor.fetchone()
    return CertCredentialRow(**row) if row else None


async def list_cert_credentials(conn: Connection, set_id: UUID, key_set: str, *, consumer: str | None = None) -> list[CertCredentialRow]:
    cursor = await conn.execute(
        f"""SELECT {_CERT_CREDENTIAL} FROM cert_credentials WHERE set_id = %s AND key_set = %s AND (%s::text IS NULL OR consumer = %s)
            ORDER BY created_at, id""",
        (set_id, key_set, consumer, consumer),
    )
    return [CertCredentialRow(**row) for row in await cursor.fetchall()]


async def revoke_cert_credential(conn: Connection, set_id: UUID, key_set: str, cert_id: bytes, actor: str) -> None:
    await conn.execute(
        "UPDATE cert_credentials SET revoked_at = now(), revoked_by = %s WHERE set_id = %s AND key_set = %s AND id = %s AND revoked_at IS NULL",
        (actor, set_id, key_set, cert_id),
    )


async def get_cert_revocation(conn: Connection, set_id: UUID, key_set: str, kind: str, value: str) -> CertRevocationRow | None:
    cursor = await conn.execute(
        f"SELECT {_CERT_REVOCATION} FROM cert_revocations WHERE set_id = %s AND key_set = %s AND kind = %s AND value = %s FOR NO KEY UPDATE",
        (set_id, key_set, kind, value),
    )
    row = await cursor.fetchone()
    return CertRevocationRow(**row) if row else None


async def insert_cert_revocation(
    conn: Connection, set_id: UUID, key_set: str, kind: str, value: str, until: datetime, actor: str
) -> CertRevocationRow:
    """Raises psycopg.errors.CheckViolation (`credential_set_full`) at the cap of the key set."""
    cursor = await conn.execute(
        f"""INSERT INTO cert_revocations (set_id, key_set, kind, value, until, created_by) VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING {_CERT_REVOCATION}""",
        (set_id, key_set, kind, value, until, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return CertRevocationRow(**row)


async def extend_cert_revocation(conn: Connection, set_id: UUID, key_set: str, kind: str, value: str, until: datetime) -> CertRevocationRow:
    cursor = await conn.execute(
        f"""UPDATE cert_revocations SET until = %s WHERE set_id = %s AND key_set = %s AND kind = %s AND value = %s
            RETURNING {_CERT_REVOCATION}""",
        (until, set_id, key_set, kind, value),
    )
    row = await cursor.fetchone()
    assert row is not None
    return CertRevocationRow(**row)


async def list_cert_revocations(conn: Connection, set_id: UUID, key_set: str) -> list[CertRevocationRow]:
    cursor = await conn.execute(
        f"SELECT {_CERT_REVOCATION} FROM cert_revocations WHERE set_id = %s AND key_set = %s ORDER BY created_at, kind, value", (set_id, key_set)
    )
    return [CertRevocationRow(**row) for row in await cursor.fetchall()]


# ---- what each node acknowledged ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeCredentialStatus:
    node_id: str
    key_set: str
    epoch: int
    generation: int
    result: str
    error_code: str | None
    updated_at: datetime


async def record_node_result(
    conn: Connection, set_id: UUID, node_id: str, key_set: str, epoch: int, generation: int, result: str, error_code: str | None
) -> None:
    await conn.execute(
        """INSERT INTO node_credential_status (set_id, node_id, key_set, epoch, generation, result, error_code)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (node_id, key_set) DO UPDATE SET set_id = EXCLUDED.set_id, epoch = EXCLUDED.epoch,
               generation = EXCLUDED.generation, result = EXCLUDED.result, error_code = EXCLUDED.error_code, updated_at = now()""",
        (set_id, node_id, key_set, epoch, generation, result, error_code),
    )


async def node_statuses(conn: Connection, set_id: UUID) -> list[NodeCredentialStatus]:
    cursor = await conn.execute(
        """SELECT node_id, key_set, epoch, generation, result, error_code, updated_at FROM node_credential_status
           WHERE set_id = %s ORDER BY key_set COLLATE "C", node_id COLLATE "C" """,
        (set_id,),
    )
    return [NodeCredentialStatus(**row) for row in await cursor.fetchall()]


async def node_statuses_of(conn: Connection, set_id: UUID, node_ids: list[str]) -> dict[str, list[NodeCredentialStatus]]:
    cursor = await conn.execute(
        """SELECT node_id, key_set, epoch, generation, result, error_code, updated_at FROM node_credential_status
           WHERE set_id = %s AND node_id = ANY(%s) ORDER BY key_set COLLATE "C" """,
        (set_id, node_ids),
    )
    found: dict[str, list[NodeCredentialStatus]] = {}
    for row in await cursor.fetchall():
        found.setdefault(row["node_id"], []).append(NodeCredentialStatus(**row))
    return found
