"""`secrets`, `secret_versions` and `revision_secrets` (E2 spec 9.2). Values are envelope ciphertext; this
module never sees plaintext. Call inside a transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.secret_digest import secrets_sha256
from gateway_control.secret_keys import Sealed
from gateway_control.store.pool import Connection


class VersionLimit(Exception):
    """A secret already has `MAX_VERSIONS_PER_SECRET` versions (retired and revoked ones count)."""


@dataclass(frozen=True)
class SecretRow:
    set_id: UUID
    secret_id: str
    kind: str
    created_by: str
    created_at: datetime


@dataclass(frozen=True)
class VersionRow:
    set_id: UUID
    secret_id: str
    version: int
    media_type: str
    sha256: bytes
    created_by: str
    created_at: datetime
    retired_at: datetime | None
    revoked_at: datetime | None


_SECRET = "set_id, secret_id, kind, created_by, created_at"
_VERSION = "set_id, secret_id, version, media_type, sha256, created_by, created_at, retired_at, revoked_at"


async def create_secret(conn: Connection, set_id: UUID, secret_id: str, kind: str, actor: str) -> SecretRow:
    """Raises psycopg.errors.UniqueViolation when the id exists in the set."""
    cursor = await conn.execute(
        f"INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, %s, %s, %s) RETURNING {_SECRET}",
        (set_id, secret_id, kind, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return SecretRow(**row)


async def get_secret(conn: Connection, set_id: UUID, secret_id: str, *, lock: bool = False) -> SecretRow | None:
    cursor = await conn.execute(
        f"SELECT {_SECRET} FROM secrets WHERE set_id = %s AND secret_id = %s" + (" FOR UPDATE" if lock else ""),
        (set_id, secret_id),
    )
    row = await cursor.fetchone()
    return SecretRow(**row) if row else None


MAX_SECRETS_PER_SET = 256
MAX_VERSIONS_PER_SECRET = 100
LISTED_VERSIONS = 20


async def lock_set_secrets(conn: Connection, set_id: UUID) -> None:
    """Serialises the limit checks of one set (released at the end of the transaction)."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"secrets:{set_id}",))


async def count_secrets(conn: Connection, set_id: UUID) -> int:
    cursor = await conn.execute("SELECT count(*) AS n FROM secrets WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None
    return int(row["n"])


async def next_version(conn: Connection, set_id: UUID, secret_id: str) -> int:
    """The version a new row gets. The caller holds the secret row's lock (`get_secret(lock=True)`)."""
    cursor = await conn.execute(
        "SELECT coalesce(max(version), 0) + 1 AS next, count(*) AS total FROM secret_versions WHERE set_id = %s AND secret_id = %s",
        (set_id, secret_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    if int(row["total"]) >= MAX_VERSIONS_PER_SECRET:
        raise VersionLimit
    return int(row["next"])


async def add_version(
    conn: Connection, set_id: UUID, secret_id: str, version: int, media_type: str, sha256: bytes, sealed: Sealed, actor: str
) -> VersionRow:
    cursor = await conn.execute(
        f"""INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce,
                                         wrapped_key, wrap_nonce, kek_id, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_VERSION}""",
        (set_id, secret_id, version, media_type, sha256, sealed.ciphertext, sealed.nonce, sealed.wrapped_key,
         sealed.wrap_nonce, sealed.kek_id, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return VersionRow(**row)


async def versions_of(conn: Connection, set_id: UUID, secret_id: str) -> list[VersionRow]:
    cursor = await conn.execute(
        f"SELECT {_VERSION} FROM secret_versions WHERE set_id = %s AND secret_id = %s ORDER BY version", (set_id, secret_id)
    )
    return [VersionRow(**row) for row in await cursor.fetchall()]


async def all_secrets(conn: Connection, set_id: UUID) -> list[tuple[SecretRow, list[VersionRow]]]:
    """Every secret of the set with its versions, in byte order of the id (not the database collation)."""
    cursor = await conn.execute(f'SELECT {_SECRET} FROM secrets WHERE set_id = %s ORDER BY secret_id COLLATE "C"', (set_id,))
    secrets = [SecretRow(**row) for row in await cursor.fetchall()]
    cursor = await conn.execute(
        f'SELECT {_VERSION} FROM secret_versions WHERE set_id = %s ORDER BY secret_id COLLATE "C", version', (set_id,)
    )
    grouped: dict[str, list[VersionRow]] = {}
    for row in await cursor.fetchall():
        grouped.setdefault(row["secret_id"], []).append(VersionRow(**row))
    return [(s, grouped.get(s.secret_id, [])) for s in secrets]


async def mark(conn: Connection, set_id: UUID, secret_id: str, version: int, *, revoke: bool, actor: str) -> VersionRow | None:
    """Sets `retired_at` (or `revoked_at` and `revoked_by`) once; a repeat keeps the first time."""
    if revoke:
        sql = """UPDATE secret_versions SET revoked_at = coalesce(revoked_at, now()), revoked_by = coalesce(revoked_by, %s)
                 WHERE set_id = %s AND secret_id = %s AND version = %s RETURNING """ + _VERSION
        args: tuple = (actor, set_id, secret_id, version)
    else:
        sql = """UPDATE secret_versions SET retired_at = coalesce(retired_at, now())
                 WHERE set_id = %s AND secret_id = %s AND version = %s RETURNING """ + _VERSION
        args = (set_id, secret_id, version)
    cursor = await conn.execute(sql, args)
    row = await cursor.fetchone()
    return VersionRow(**row) if row else None


async def is_pinned(conn: Connection, set_id: UUID, secret_id: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 AS one FROM revision_secrets WHERE set_id = %s AND secret_id = %s LIMIT 1", (set_id, secret_id)
    )
    return await cursor.fetchone() is not None


async def delete_secret(conn: Connection, set_id: UUID, secret_id: str) -> bool:
    await conn.execute("DELETE FROM secret_versions WHERE set_id = %s AND secret_id = %s", (set_id, secret_id))
    cursor = await conn.execute("DELETE FROM secrets WHERE set_id = %s AND secret_id = %s RETURNING 1 AS one", (set_id, secret_id))
    return await cursor.fetchone() is not None


async def pin_candidates(conn: Connection, set_id: UUID, ids: list[str]) -> dict[str, VersionRow]:
    """For each id, the highest version that is neither retired nor revoked (what a publish pins)."""
    if not ids:
        return {}
    cursor = await conn.execute(
        f"""SELECT DISTINCT ON (secret_id) {_VERSION} FROM secret_versions
            WHERE set_id = %s AND secret_id = ANY(%s) AND retired_at IS NULL AND revoked_at IS NULL
            ORDER BY secret_id, version DESC""",
        (set_id, ids),
    )
    return {row["secret_id"]: VersionRow(**row) for row in await cursor.fetchall()}


async def sealed_of(conn: Connection, set_id: UUID, secret_id: str, version: int) -> tuple[str, Sealed] | None:
    """`(kind, sealed)` of one stored version, for the distributor and rewrap."""
    cursor = await conn.execute(
        """SELECT s.kind, v.ciphertext, v.nonce, v.wrapped_key, v.wrap_nonce, v.kek_id
           FROM secret_versions v JOIN secrets s ON s.set_id = v.set_id AND s.secret_id = v.secret_id
           WHERE v.set_id = %s AND v.secret_id = %s AND v.version = %s""",
        (set_id, secret_id, version),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return row["kind"], Sealed(bytes(row["ciphertext"]), bytes(row["nonce"]), bytes(row["wrapped_key"]), bytes(row["wrap_nonce"]), row["kek_id"])


@dataclass(frozen=True)
class Pin:
    secret_id: str
    version: int
    sha256: bytes


def pin_digest(pins: list[Pin]) -> bytes:
    return secrets_sha256([(p.secret_id, str(p.version), p.sha256) for p in pins])


async def insert_pins(conn: Connection, set_id: UUID, generation: int, pins: list[Pin]) -> None:
    """The digest of each pin must be the digest of the version it names (a foreign key enforces it)."""
    for pin in pins:
        await conn.execute(
            "INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256) VALUES (%s, %s, %s, %s, %s)",
            (set_id, generation, pin.secret_id, pin.version, pin.sha256),
        )


async def pins_of(conn: Connection, set_id: UUID, generation: int) -> list[Pin]:
    cursor = await conn.execute(
        'SELECT secret_id, version, sha256 FROM revision_secrets WHERE set_id = %s AND generation = %s ORDER BY secret_id COLLATE "C"',
        (set_id, generation),
    )
    return [Pin(r["secret_id"], int(r["version"]), bytes(r["sha256"])) for r in await cursor.fetchall()]


MAX_BUNDLE_SECRETS = 64  # the node's MAX_SECRETS (Task 5)
MAX_BUNDLE_BYTES = 3_145_728  # the node's MAX_SECRET_TOTAL_BYTES (Task 5)


async def lock_referenced(conn: Connection, set_id: UUID, ids: list[str]) -> None:
    """A shared lock on each referenced secret row, in id order (the order makes two publishes that share
    secrets wait for each other instead of deadlocking). The endpoints that change a secret lock the same
    row `FOR UPDATE`, so one of two concurrent changes waits for the other. Statements of a transaction at the
    default READ COMMITTED level see what was committed before the lock was granted, which is what the
    `pin_candidates` read that follows needs. The caller sets the transaction's lock timeout."""
    if ids:
        await conn.execute(
            'SELECT secret_id FROM secrets WHERE set_id = %s AND secret_id = ANY(%s) ORDER BY secret_id COLLATE "C" FOR SHARE',
            (set_id, ids),
        )


async def revoked_ids(conn: Connection, set_id: UUID, ids: list[str]) -> set[str]:
    """Which of `ids` have a revoked version."""
    if not ids:
        return set()
    cursor = await conn.execute(
        "SELECT DISTINCT secret_id FROM secret_versions WHERE set_id = %s AND secret_id = ANY(%s) AND revoked_at IS NOT NULL",
        (set_id, ids),
    )
    return {row["secret_id"] for row in await cursor.fetchall()}


async def value_bytes(conn: Connection, set_id: UUID, pins: list[Pin]) -> int:
    """The total size of the values `pins` name, from the stored ciphertext (a GCM tag is 16 bytes)."""
    if not pins:
        return 0
    cursor = await conn.execute(
        """SELECT coalesce(sum(octet_length(v.ciphertext) - 16), 0) AS total
           FROM secret_versions v
           JOIN unnest(%s::text[], %s::int[]) AS p(secret_id, version) ON v.secret_id = p.secret_id AND v.version = p.version
           WHERE v.set_id = %s""",
        ([p.secret_id for p in pins], [p.version for p in pins], set_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row["total"])


async def revoked_among(conn: Connection, set_id: UUID, pins: list[Pin]) -> list[Pin]:
    """The pins whose version is revoked now."""
    if not pins:
        return []
    cursor = await conn.execute(
        """SELECT v.secret_id, v.version
           FROM secret_versions v
           JOIN unnest(%s::text[], %s::int[]) AS p(secret_id, version) ON v.secret_id = p.secret_id AND v.version = p.version
           WHERE v.set_id = %s AND v.revoked_at IS NOT NULL""",
        ([p.secret_id for p in pins], [p.version for p in pins], set_id),
    )
    revoked = {(row["secret_id"], int(row["version"])) for row in await cursor.fetchall()}
    return [pin for pin in pins if (pin.secret_id, pin.version) in revoked]


@dataclass(frozen=True)
class SealedPin:
    """A pinned version as the distributor needs it: the pin, the kind and media type, and the stored
    ciphertext. No plaintext."""

    pin: Pin
    kind: str
    media_type: str
    sealed: Sealed


async def sealed_pins(conn: Connection, set_id: UUID, generation: int) -> list[SealedPin]:
    cursor = await conn.execute(
        """SELECT p.secret_id, p.version, p.sha256, s.kind, v.media_type, v.ciphertext, v.nonce, v.wrapped_key,
                  v.wrap_nonce, v.kek_id
           FROM revision_secrets p
           JOIN secret_versions v ON v.set_id = p.set_id AND v.secret_id = p.secret_id AND v.version = p.version
           JOIN secrets s ON s.set_id = v.set_id AND s.secret_id = v.secret_id
           WHERE p.set_id = %s AND p.generation = %s ORDER BY p.secret_id COLLATE "C\"""",
        (set_id, generation),
    )
    return [
        SealedPin(
            Pin(r["secret_id"], int(r["version"]), bytes(r["sha256"])),
            r["kind"],
            r["media_type"],
            Sealed(bytes(r["ciphertext"]), bytes(r["nonce"]), bytes(r["wrapped_key"]), bytes(r["wrap_nonce"]), r["kek_id"]),
        )
        for r in await cursor.fetchall()
    ]
