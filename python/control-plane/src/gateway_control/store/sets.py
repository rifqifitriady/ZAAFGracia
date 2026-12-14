"""`deployment_sets` (spec §5.1): created with their draft at version 0, never deleted in C1."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class DeploymentSet:
    id: UUID
    name: str
    created_at: datetime


@dataclass(frozen=True)
class SetSummary:
    id: UUID
    name: str
    created_at: datetime
    generation: int
    draft_version: int


_SUMMARY = """
SELECT s.id, s.name, s.created_at, d.version AS draft_version,
       coalesce((SELECT max(r.generation) FROM revisions r WHERE r.set_id = s.id), 0) AS generation
FROM deployment_sets s JOIN drafts d ON d.set_id = s.id
"""


async def get(conn: Connection, set_id: UUID) -> DeploymentSet | None:
    cursor = await conn.execute("SELECT id, name, created_at FROM deployment_sets WHERE id = %s", (set_id,))
    row = await cursor.fetchone()
    return DeploymentSet(**row) if row else None


async def lock(conn: Connection, set_id: UUID) -> None:
    """Row lock on the set for the rest of the transaction (publish serialisation).

    FOR NO KEY UPDATE conflicts with itself, so publishes of one set run one at a time, but not with
    the FOR KEY SHARE lock every foreign-key check to the set takes: draft, validation and audit
    writes on the set do not wait for a publish to commit."""
    await conn.execute("SELECT id FROM deployment_sets WHERE id = %s FOR NO KEY UPDATE", (set_id,))


async def all_sets(conn: Connection) -> list[DeploymentSet]:
    cursor = await conn.execute("SELECT id, name, created_at FROM deployment_sets ORDER BY name")
    return [DeploymentSet(**row) for row in await cursor.fetchall()]


async def summaries(conn: Connection) -> list[SetSummary]:
    cursor = await conn.execute(_SUMMARY + " ORDER BY s.name")
    return [SetSummary(**row) for row in await cursor.fetchall()]


async def summary(conn: Connection, set_id: UUID) -> SetSummary | None:
    cursor = await conn.execute(_SUMMARY + " WHERE s.id = %s", (set_id,))
    row = await cursor.fetchone()
    return SetSummary(**row) if row else None


async def create(conn: Connection, name: str) -> DeploymentSet:
    """Raises psycopg.errors.UniqueViolation when the name exists. Call inside a transaction."""
    cursor = await conn.execute("INSERT INTO deployment_sets (name) VALUES (%s) RETURNING id, name, created_at", (name,))
    row = await cursor.fetchone()
    assert row is not None
    await conn.execute("INSERT INTO drafts (set_id) VALUES (%s)", (row["id"],))
    return DeploymentSet(**row)
