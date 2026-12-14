"""`role_assignments` (spec §4): per-user overrides, global (set_id NULL) or per set."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class Assignment:
    subject: str
    set_id: UUID | None
    role: str
    granted_by: str
    ts: datetime


_COLUMNS = "subject, set_id, role, granted_by, ts"


async def overrides_for(conn: Connection, subject: str) -> dict[UUID | None, str]:
    cursor = await conn.execute("SELECT set_id, role FROM role_assignments WHERE subject = %s", (subject,))
    return {row["set_id"]: row["role"] for row in await cursor.fetchall()}


async def find(conn: Connection, subject: str | None, set_id: UUID | None) -> list[Assignment]:
    cursor = await conn.execute(
        f"""SELECT {_COLUMNS} FROM role_assignments
            WHERE (%s::text IS NULL OR subject = %s) AND (%s::uuid IS NULL OR set_id = %s)
            ORDER BY subject, set_id NULLS FIRST""",
        (subject, subject, set_id, set_id),
    )
    return [Assignment(**row) for row in await cursor.fetchall()]


async def upsert(conn: Connection, subject: str, set_id: UUID | None, role: str, granted_by: str) -> tuple[Assignment, str | None]:
    """Returns the stored row and the previous role (None when the row is new). Call inside a transaction."""
    # A row that does not exist yet cannot be locked, so serialise per scope first; otherwise
    # concurrent first grants all read "no previous role" and the audit trail is wrong.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s || '/' || coalesce(%s::text, ''), 0))", (subject, set_id)
    )
    cursor = await conn.execute(
        "SELECT role FROM role_assignments WHERE subject = %s AND set_id IS NOT DISTINCT FROM %s FOR UPDATE",
        (subject, set_id),
    )
    previous = await cursor.fetchone()
    cursor = await conn.execute(
        f"""INSERT INTO role_assignments (subject, set_id, role, granted_by) VALUES (%s, %s, %s, %s)
            ON CONFLICT ON CONSTRAINT role_assignments_scope
            DO UPDATE SET role = EXCLUDED.role, granted_by = EXCLUDED.granted_by, ts = now()
            RETURNING {_COLUMNS}""",
        (subject, set_id, role, granted_by),
    )
    row = await cursor.fetchone()
    assert row is not None
    return Assignment(**row), previous["role"] if previous else None


async def delete(conn: Connection, subject: str, set_id: UUID | None) -> str | None:
    """Returns the deleted role, or None when there was no row."""
    cursor = await conn.execute(
        "DELETE FROM role_assignments WHERE subject = %s AND set_id IS NOT DISTINCT FROM %s RETURNING role",
        (subject, set_id),
    )
    row = await cursor.fetchone()
    return row["role"] if row else None
