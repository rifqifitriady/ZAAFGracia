"""`outbox` (spec §10): the transactional hand-off from publish (C1) to the distributor (C2).

Write side: `insert` in the publish transaction, with `pg_notify('gateway_control_outbox', set_id)`,
which PostgreSQL delivers only on commit. Read side (C2): `claim` inside the consumer's transaction
(`FOR UPDATE SKIP LOCKED`, so two consumers never get the same row) and `mark_delivered`, which
stamps every undelivered row of the set up to a generation (newest-full-snapshot delivery).
At-least-once: the consumer keys its work by (set_id, generation) and is idempotent.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.store.pool import Connection

CHANNEL = "gateway_control_outbox"


@dataclass(frozen=True)
class OutboxItem:
    id: int
    set_id: UUID
    generation: int
    created_at: datetime


async def insert(conn: Connection, set_id: UUID, generation: int) -> None:
    await conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, %s)", (set_id, generation))
    await conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, str(set_id)))


async def claim(conn: Connection, limit: int, *, after: int = 0) -> list[OutboxItem]:
    """Undelivered rows with `id > after`, oldest first (`after` lets one pass step past rows it
    could not deliver, C2)."""
    cursor = await conn.execute(
        """SELECT id, set_id, generation, created_at FROM outbox WHERE delivered_at IS NULL AND id > %s
           ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED""",
        (after, limit),
    )
    return [OutboxItem(**row) for row in await cursor.fetchall()]


async def mark_delivered(conn: Connection, set_id: UUID, up_to_generation: int) -> int:
    cursor = await conn.execute(
        "UPDATE outbox SET delivered_at = now() WHERE set_id = %s AND generation <= %s AND delivered_at IS NULL",
        (set_id, up_to_generation),
    )
    return cursor.rowcount
