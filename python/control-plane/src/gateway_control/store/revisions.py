"""`revisions` (spec §5.1): immutable, gapless generations per set (the trigger enforces both).

C3 (§6): `kind` is `publish` or `rollback` (with `rollback_of`, the generation whose content it
republishes); `max_stale_seconds` is the set policy's limit when the revision was inserted."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class Revision:
    set_id: UUID
    generation: int
    content_sha256: bytes
    published_by: str
    published_at: datetime
    draft_version: int
    kind: str = "publish"
    rollback_of: int | None = None
    max_stale_seconds: int | None = None
    document: bytes | None = None


_META = "set_id, generation, content_sha256, published_by, published_at, draft_version, kind, rollback_of, max_stale_seconds"


async def current_generation(conn: Connection, set_id: UUID) -> int:
    cursor = await conn.execute("SELECT coalesce(max(generation), 0) AS g FROM revisions WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None
    return int(row["g"])


async def latest(conn: Connection, set_id: UUID) -> Revision | None:
    cursor = await conn.execute(
        f"SELECT {_META} FROM revisions WHERE set_id = %s ORDER BY generation DESC LIMIT 1", (set_id,)
    )
    row = await cursor.fetchone()
    return Revision(**row) if row else None


async def insert(
    conn: Connection,
    set_id: UUID,
    generation: int,
    sha: bytes,
    document: bytes,
    actor: str,
    draft_version: int,
    *,
    max_stale_seconds: int | None,
    rollback_of: int | None = None,
) -> Revision:
    """A `publish` revision, or a `rollback` one when `rollback_of` is given."""
    cursor = await conn.execute(
        f"""INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version, kind,
                                   rollback_of, max_stale_seconds)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_META}""",
        (set_id, generation, sha, document, actor, draft_version, "publish" if rollback_of is None else "rollback",
         rollback_of, max_stale_seconds),
    )
    row = await cursor.fetchone()
    assert row is not None
    return Revision(**row)


async def page(conn: Connection, set_id: UUID, before: int | None, limit: int) -> list[Revision]:
    """Newest first, metadata only."""
    cursor = await conn.execute(
        f"""SELECT {_META} FROM revisions WHERE set_id = %s AND (%s::bigint IS NULL OR generation < %s)
            ORDER BY generation DESC LIMIT %s""",
        (set_id, before, before, limit),
    )
    return [Revision(**row) for row in await cursor.fetchall()]


async def get(conn: Connection, set_id: UUID, generation: int) -> Revision | None:
    cursor = await conn.execute(
        f"SELECT {_META}, document FROM revisions WHERE set_id = %s AND generation = %s", (set_id, generation)
    )
    row = await cursor.fetchone()
    return Revision(**row) if row else None


async def meta(conn: Connection, set_id: UUID, generation: int) -> Revision | None:
    """Revision `generation` without its document."""
    cursor = await conn.execute(f"SELECT {_META} FROM revisions WHERE set_id = %s AND generation = %s", (set_id, generation))
    row = await cursor.fetchone()
    return Revision(**row) if row else None
