"""Audit rows (spec §9).

A mutating request is audited when it is authenticated and ends in 2xx, 403, 409, 412, 428 or a
server failure (500, 502, 503, 504). Success rows are written by the endpoint inside its own
transaction; `audited` writes refusals and failures afterwards, in a transaction of their own.
`details` is an allow-list: never a document, gatewayd message, token, claim set or DSN.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from gateway_control.logs import log
from gateway_control.problems import Problem
from gateway_control.store import audit as audit_store
from gateway_control.store.pool import Connection, Database

AUDITED_STATUSES = frozenset({403, 409, 412, 428, 500, 502, 503, 504})
DETAIL_KEYS = frozenset(
    {
        "name",
        "draft_version",
        "content_sha256",
        "generation",
        "valid",
        "error_count",
        "error_codes",
        "problem_code",
        "subject",
        "role",
        "previous_role",
    }
)
MAX_ERROR_CODES = 20


def result_for(status: int) -> str:
    if 200 <= status < 300:
        return "ok"
    if status == 403:
        return "denied"
    if status in (409, 412, 428):
        return "conflict"
    return "error"


def clean_details(details: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(details) - DETAIL_KEYS)
    if unknown:
        raise ValueError(f"audit detail not allowed: {unknown[0]}")
    cleaned = {key: value for key, value in details.items() if value is not None}
    if "error_codes" in cleaned:
        cleaned["error_codes"] = list(dict.fromkeys(cleaned["error_codes"]))[:MAX_ERROR_CODES]
    return cleaned


@dataclass
class AuditEntry:
    actor: str
    role: str | None
    action: str
    set_id: UUID | None
    request_id: str
    details: dict[str, Any] = field(default_factory=dict)


async def write(conn: Connection, entry: AuditEntry, result: str) -> None:
    """Writes the row inside the caller's transaction."""
    await audit_store.insert(
        conn,
        actor=entry.actor,
        role=entry.role,
        action=entry.action,
        set_id=entry.set_id,
        result=result,
        request_id=entry.request_id,
        details=clean_details(entry.details),
    )


async def record(db: Database, entry: AuditEntry, result: str) -> None:
    """Writes the row in a transaction of its own; a failure is logged, never raised."""
    try:
        async with db.connection() as conn, conn.transaction():
            await write(conn, entry, result)
    except Exception as error:
        log("audit_write_failed", level="error", request_id=entry.request_id, reason=type(error).__name__)


@asynccontextmanager
async def audited(db: Database, entry: AuditEntry) -> AsyncIterator[AuditEntry]:
    """Audits a refusal or failure raised inside the block, then re-raises it."""
    try:
        yield entry
    except Problem as problem:
        if problem.status in AUDITED_STATUSES:
            entry.details["problem_code"] = problem.code
            await record(db, entry, result_for(problem.status))
        raise
    except Exception:
        entry.details["problem_code"] = "internal"
        await record(db, entry, "error")
        raise
