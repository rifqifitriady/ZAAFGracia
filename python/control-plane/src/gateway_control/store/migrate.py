"""Versioned SQL migrations (spec §5.1): `NNNN_name.sql` files shipped as package data.

Each pending file runs in its own transaction, in numeric order, under a session advisory lock so
concurrent runners serialise. A recorded migration whose file checksum changed refuses to run.
Down-migrations are not supported.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable

import psycopg

# Arbitrary, fixed key for pg_advisory_lock: only gateway-control migration runners take it.
MIGRATION_LOCK_KEY = 7_302_021_401
FILE_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")

SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version int PRIMARY KEY,
    name text NOT NULL,
    sha256 text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


class MigrationError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str
    sha256: str


def load_migrations(directory: Traversable | None = None) -> list[Migration]:
    folder = directory or resources.files("gateway_control").joinpath("migrations")
    found: list[Migration] = []
    for entry in folder.iterdir():
        match = FILE_RE.fullmatch(entry.name)
        if match is None:
            continue
        data = entry.read_bytes()
        found.append(Migration(int(match.group(1)), match.group(2), data.decode("utf-8"), hashlib.sha256(data).hexdigest()))
    found.sort(key=lambda m: m.version)
    versions = [m.version for m in found]
    if len(set(versions)) != len(versions):
        raise MigrationError("migration_duplicate", "two migration files share a version")
    return found


def _recorded(conn: psycopg.Connection) -> dict[int, str]:
    exists = conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL").fetchone()
    if not exists or not exists[0]:
        return {}
    return {version: sha for version, sha in conn.execute("SELECT version, sha256 FROM schema_migrations")}


def _check(recorded: dict[int, str], migrations: list[Migration]) -> list[Migration]:
    known = {m.version: m for m in migrations}
    for version, sha in recorded.items():
        migration = known.get(version)
        if migration is None:
            raise MigrationError("migration_unknown", f"the database has migration {version:04d}, which this release does not ship")
        if migration.sha256 != sha:
            raise MigrationError("migration_checksum_mismatch", f"migration {version:04d} changed after it was applied")
    return [m for m in migrations if m.version not in recorded]


def pending(conn: psycopg.Connection, migrations: list[Migration]) -> list[Migration]:
    """Migrations not yet applied. Raises MigrationError on a checksum mismatch."""
    return _check(_recorded(conn), migrations)


def migrate(conn: psycopg.Connection, migrations: list[Migration]) -> list[int]:
    """Applies every pending migration; returns the versions applied. `conn` must be autocommit."""
    if not conn.autocommit:
        # Otherwise the advisory lock would sit in an open transaction and be released (unlocked)
        # before the caller commits, so two runners could interleave.
        raise ValueError("migrate() needs an autocommit connection")
    conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
    try:
        conn.execute(SCHEMA_MIGRATIONS_DDL)
        applied: list[int] = []
        for migration in _check(_recorded(conn), migrations):
            with conn.transaction():
                conn.execute(migration.sql.encode("utf-8"))
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, sha256) VALUES (%s, %s, %s)",
                    (migration.version, migration.name, migration.sha256),
                )
            applied.append(migration.version)
        return applied
    finally:
        _unlock(conn)


def _unlock(conn: psycopg.Connection) -> None:
    """Releases the session lock. A lost connection already released it (the server drops session
    locks with the session), and an error here must never replace the one being propagated."""
    if conn.closed or conn.broken:
        return
    try:
        conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
    except psycopg.Error:
        pass
