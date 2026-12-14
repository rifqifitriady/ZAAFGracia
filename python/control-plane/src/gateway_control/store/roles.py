"""`role_assignments` (spec §4): per-user overrides, global (set_id NULL) or per set."""

from __future__ import annotations

from uuid import UUID

from gateway_control.store.pool import Connection


async def overrides_for(conn: Connection, subject: str) -> dict[UUID | None, str]:
    cursor = await conn.execute("SELECT set_id, role FROM role_assignments WHERE subject = %s", (subject,))
    return {row["set_id"]: row["role"] for row in await cursor.fetchall()}
