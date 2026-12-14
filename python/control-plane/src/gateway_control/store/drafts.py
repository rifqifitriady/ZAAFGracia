"""`drafts` (spec §5.1, §5.2): one row per set; `version` is the ETag; the document is stored as the
canonical bytes that are validated, hashed and published."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from gateway_control.store.pool import Connection

MAX_DOCUMENT_BYTES = 4_194_304


def canonical_bytes(document: dict[str, Any]) -> bytes:
    """Spec §5.2. Raises ValueError for NaN or infinite numbers."""
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Draft:
    set_id: UUID
    version: int
    document: bytes | None
    updated_by: str | None
    updated_at: datetime


_COLUMNS = "set_id, version, document, updated_by, updated_at"


async def get(conn: Connection, set_id: UUID) -> Draft:
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM drafts WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    if row is None:
        raise LookupError("draft row missing")
    return Draft(**row)


async def update(conn: Connection, set_id: UUID, expected_version: int, document: bytes, actor: str) -> Draft | None:
    """Compare-and-set on `version`; None when the stored version is not `expected_version`."""
    cursor = await conn.execute(
        f"""UPDATE drafts SET version = version + 1, document = %s, updated_by = %s, updated_at = now()
            WHERE set_id = %s AND version = %s RETURNING {_COLUMNS}""",
        (document, actor, set_id, expected_version),
    )
    row = await cursor.fetchone()
    return Draft(**row) if row else None
