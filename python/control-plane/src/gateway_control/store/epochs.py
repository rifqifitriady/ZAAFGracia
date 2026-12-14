"""`set_epochs` (C2 spec §6, §8): one epoch per deployment set, from 1, raised only by `fence`."""

from __future__ import annotations

from uuid import UUID

from gateway_control.store.pool import Connection


async def get(conn: Connection, set_id: UUID) -> int:
    cursor = await conn.execute("SELECT epoch FROM set_epochs WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None, "every set has an epoch row (0002 trigger)"
    return int(row["epoch"])


async def for_sets(conn: Connection, set_ids: list[UUID]) -> dict[UUID, int]:
    cursor = await conn.execute("SELECT set_id, epoch FROM set_epochs WHERE set_id = ANY(%s)", (set_ids,))
    return {row["set_id"]: int(row["epoch"]) for row in await cursor.fetchall()}


async def fence(conn: Connection, set_id: UUID, actor: str) -> tuple[int, int]:
    """Raises the epoch to max(current, highest epoch a node of the set reported in Hello) + 1.
    Call inside a transaction that holds the set lock. Returns (previous, new)."""
    previous = await get(conn, set_id)
    cursor = await conn.execute(
        """SELECT coalesce(max(s.reported_epoch), 0) AS reported
           FROM node_status s JOIN node_identities n ON n.node_id = s.node_id
           WHERE n.set_id = %s""",
        (set_id,),
    )
    row = await cursor.fetchone()
    assert row is not None
    epoch = max(previous, int(row["reported"])) + 1
    await conn.execute(
        "UPDATE set_epochs SET epoch = %s, updated_by = %s, updated_at = now() WHERE set_id = %s",
        (epoch, actor, set_id),
    )
    return previous, epoch
