"""`outbox` (spec §10), write side: one row per committed revision, inserted in the publish
transaction, with `pg_notify('gateway_control_outbox', set_id)`, which PostgreSQL delivers only on
commit. C1 never deletes rows."""

from __future__ import annotations

from uuid import UUID

from gateway_control.store.pool import Connection

CHANNEL = "gateway_control_outbox"


async def insert(conn: Connection, set_id: UUID, generation: int) -> None:
    await conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, %s)", (set_id, generation))
    await conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, str(set_id)))
