"""`node_identities` (C2 spec §8): node id -> deployment set, managed through the Admin API.
INSERT and DELETE notify `gateway_control_registry` (trigger), so the distributor reacts at once."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class NodeIdentity:
    node_id: str
    set_id: UUID
    description: str | None
    canary: bool
    created_by: str
    created_at: datetime
    updated_by: str
    updated_at: datetime


_COLUMNS = "node_id, set_id, description, canary, created_by, created_at, updated_by, updated_at"


async def get(conn: Connection, node_id: str) -> NodeIdentity | None:
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM node_identities WHERE node_id = %s", (node_id,))
    row = await cursor.fetchone()
    return NodeIdentity(**row) if row else None


async def create(
    conn: Connection, node_id: str, set_id: UUID, description: str | None, actor: str, *, canary: bool = False
) -> NodeIdentity:
    """Raises psycopg.errors.UniqueViolation when the node id is registered."""
    cursor = await conn.execute(
        f"""INSERT INTO node_identities (node_id, set_id, description, canary, created_by, updated_by)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING {_COLUMNS}""",
        (node_id, set_id, description, canary, actor, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return NodeIdentity(**row)


async def update(
    conn: Connection,
    node_id: str,
    description: str | None,
    actor: str,
    *,
    set_id: UUID | None = None,
    canary: bool | None = None,
) -> NodeIdentity | None:
    """With `set_id`, only a registration still in that set is updated (the caller's role was checked
    on it), so a delete and re-register in another set meanwhile gives None, not a foreign update.
    `canary` None keeps the flag; it applies from the next rollout (C3 §4.2)."""
    cursor = await conn.execute(
        f"""UPDATE node_identities SET description = %s, canary = coalesce(%s, canary), updated_by = %s, updated_at = now()
            WHERE node_id = %s AND (%s::uuid IS NULL OR set_id = %s) RETURNING {_COLUMNS}""",
        (description, canary, actor, node_id, set_id, set_id),
    )
    row = await cursor.fetchone()
    return NodeIdentity(**row) if row else None


async def delete(conn: Connection, node_id: str, *, set_id: UUID | None = None) -> bool:
    """With `set_id`, only a registration still in that set is deleted (see `update`)."""
    cursor = await conn.execute(
        "DELETE FROM node_identities WHERE node_id = %s AND (%s::uuid IS NULL OR set_id = %s)", (node_id, set_id, set_id)
    )
    return cursor.rowcount == 1


async def page(conn: Connection, set_ids: list[UUID], after: str | None, limit: int) -> list[NodeIdentity]:
    """Ordered by node id, only nodes of `set_ids`, starting after `after`."""
    cursor = await conn.execute(
        f"""SELECT {_COLUMNS} FROM node_identities
            WHERE set_id = ANY(%s) AND (%s::text IS NULL OR node_id > %s)
            ORDER BY node_id LIMIT %s""",
        (set_ids, after, after, limit),
    )
    return [NodeIdentity(**row) for row in await cursor.fetchall()]


async def sets_of(conn: Connection, node_ids: list[str]) -> dict[str, UUID]:
    """The registered set of each node id (missing ids are not registered)."""
    cursor = await conn.execute("SELECT node_id, set_id FROM node_identities WHERE node_id = ANY(%s)", (node_ids,))
    return {row["node_id"]: row["set_id"] for row in await cursor.fetchall()}
