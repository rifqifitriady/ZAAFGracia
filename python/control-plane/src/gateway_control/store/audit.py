"""`audit_log` (spec §5.1, §9): append-only; `details` is already filtered by gateway_control.audit."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class AuditRow:
    id: int
    ts: datetime
    actor: str
    role: str | None
    action: str
    set_id: UUID | None
    result: str
    request_id: UUID
    details: dict[str, Any]


async def insert(
    conn: Connection,
    *,
    actor: str,
    role: str | None,
    action: str,
    set_id: UUID | None,
    result: str,
    request_id: str,
    details: dict[str, Any],
) -> None:
    await conn.execute(
        """INSERT INTO audit_log (actor, role, action, set_id, result, request_id, details)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (actor, role, action, set_id, result, request_id, Jsonb(details)),
    )


async def query(
    conn: Connection,
    *,
    visible_sets: list[UUID] | None,
    set_id: UUID | None,
    action: str | None,
    actor: str | None,
    result: str | None,
    before: int | None,
    limit: int,
) -> list[AuditRow]:
    """Newest first. `visible_sets` None means every row (a caller with a global role); otherwise
    only rows of those sets (rows with no set need a global role)."""
    cursor = await conn.execute(
        """SELECT id, ts, actor, role, action, set_id, result, request_id, details FROM audit_log
           WHERE (%s::uuid[] IS NULL OR set_id = ANY(%s::uuid[]))
             AND (%s::uuid IS NULL OR set_id = %s)
             AND (%s::text IS NULL OR action = %s)
             AND (%s::text IS NULL OR actor = %s)
             AND (%s::text IS NULL OR result = %s)
             AND (%s::bigint IS NULL OR id < %s)
           ORDER BY id DESC LIMIT %s""",
        (visible_sets, visible_sets, set_id, set_id, action, action, actor, actor, result, result, before, before, limit),
    )
    return [AuditRow(**row) for row in await cursor.fetchall()]
