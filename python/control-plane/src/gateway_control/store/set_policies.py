"""`set_policies` (C3 spec §6): one rollout policy per deployment set, created with the set (0003
trigger), never deleted. `version` is the ETag of `GET/PUT .../policy`. A change takes effect at the
next publish or rollback: the soak is copied onto the rollout and the limit onto the revision."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class SetPolicy:
    set_id: UUID
    canary_soak_seconds: int
    max_stale_seconds: int | None
    version: int
    updated_by: str | None
    updated_at: datetime


_COLUMNS = "set_id, canary_soak_seconds, max_stale_seconds, version, updated_by, updated_at"


async def get(conn: Connection, set_id: UUID) -> SetPolicy:
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM set_policies WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None, "every set has a policy row (0003 trigger)"
    return SetPolicy(**row)


async def update(
    conn: Connection, set_id: UUID, expected_version: int, canary_soak_seconds: int, max_stale_seconds: int | None, actor: str
) -> SetPolicy | None:
    """Compare-and-set on `version`; None when the stored version is not `expected_version`."""
    cursor = await conn.execute(
        f"""UPDATE set_policies SET canary_soak_seconds = %s, max_stale_seconds = %s, version = version + 1,
                   updated_by = %s, updated_at = now()
            WHERE set_id = %s AND version = %s RETURNING {_COLUMNS}""",
        (canary_soak_seconds, max_stale_seconds, actor, set_id, expected_version),
    )
    row = await cursor.fetchone()
    return SetPolicy(**row) if row else None
