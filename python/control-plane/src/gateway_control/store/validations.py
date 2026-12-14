"""`validations` (spec §5.1, §6): one result per (set, content sha, gatewayd version)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class Validation:
    content_sha256: bytes
    gatewayd_version: str
    valid: bool
    errors: list[dict[str, Any]]
    checked_at: datetime


_COLUMNS = "content_sha256, gatewayd_version, valid, errors, checked_at"


async def upsert(
    conn: Connection, set_id: UUID, sha: bytes, gatewayd_version: str, valid: bool, errors: list[dict[str, Any]]
) -> Validation:
    cursor = await conn.execute(
        f"""INSERT INTO validations (set_id, content_sha256, gatewayd_version, valid, errors)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (set_id, content_sha256, gatewayd_version)
            DO UPDATE SET valid = EXCLUDED.valid, errors = EXCLUDED.errors, checked_at = now()
            RETURNING {_COLUMNS}""",
        (set_id, sha, gatewayd_version, valid, Jsonb(errors)),
    )
    row = await cursor.fetchone()
    assert row is not None
    return Validation(**row)


async def get(conn: Connection, set_id: UUID, sha: bytes, gatewayd_version: str) -> Validation | None:
    cursor = await conn.execute(
        f"SELECT {_COLUMNS} FROM validations WHERE set_id = %s AND content_sha256 = %s AND gatewayd_version = %s",
        (set_id, sha, gatewayd_version),
    )
    row = await cursor.fetchone()
    return Validation(**row) if row else None
