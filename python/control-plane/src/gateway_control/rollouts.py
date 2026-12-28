"""Rollouts (C3 spec §4, §7): list and detail (viewer), forced promotion (admin) and manual halt
(publisher) of `/api/v1/deployment-sets/{id}/rollouts`.

Promote and halt lock only the rollout row (`lock_timeout` 5 s, 503 `set_busy`), check `If-Match`
against the rollout version, then the state; each writes its audit row and
`pg_notify('gateway_control_outbox', set_id)` in its transaction, so the distributor sends every
node its new desired revision.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from gateway_control import plan
from gateway_control.audit import audited, write
from gateway_control.logs import log
from gateway_control.nodes import last_result_json, revision_ref_json
from gateway_control.problems import BIGINT_MAX, Problem, if_match_of, parse_if_match
from gateway_control.rbac import SetAccess, set_access
from gateway_control.services import get_services
from gateway_control.store import epochs as epochs_store
from gateway_control.store import node_status as status_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store import revisions as revisions_store
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store import secrets as secrets_store
from gateway_control.store.pool import Connection, utc_iso

PAGE_DEFAULT = 50
PAGE_MAX = 200

router = APIRouter(prefix="/api/v1")


def not_found() -> Problem:
    return Problem(404, "rollout_not_found", "Rollout not found.")


def parse_rollout_id(value: str) -> UUID:
    """A malformed id names no rollout: 404, as an unknown one."""
    try:
        return UUID(value)
    except ValueError:
        raise not_found() from None


def _iso(value: Any) -> str | None:
    return utc_iso(value) if value is not None else None


def summary_json(rollout: rollouts_store.Rollout) -> dict[str, Any]:
    return {
        "id": str(rollout.id),
        "state": rollout.state,
        "mode": rollout.mode,
        "target_generation": rollout.target_generation,
        "baseline_generation": rollout.baseline_generation,
        "cohort_size": len(rollout.cohort),
        "created_by": rollout.created_by,
        "created_at": utc_iso(rollout.created_at),
        "promoted_at": _iso(rollout.promoted_at),
        "ended_at": _iso(rollout.ended_at),
    }


async def detail_json(conn: Connection, rollout: rollouts_store.Rollout) -> dict[str, Any]:
    """§7.3, read in the caller's transaction."""
    set_id = rollout.set_id
    epoch = await epochs_store.get(conn, set_id)
    target = await revisions_store.meta(conn, set_id, rollout.target_generation)
    assert target is not None
    baseline = None
    if rollout.baseline_generation is not None:
        baseline = await revisions_store.meta(conn, set_id, rollout.baseline_generation)
        assert baseline is not None
    target_ref = {"epoch": epoch, "generation": target.generation, "content_sha256": target.content_sha256.hex()}
    cohort = []
    for row in await status_store.cohort(conn, set_id, rollout.cohort):
        active = revision_ref_json(row.active_epoch, row.active_generation, row.active_sha256)
        cohort.append({
            "node_id": row.node_id,
            "registered": row.registered,
            "connected": row.connected,
            "active": active,
            "on_target": active == target_ref,
            "last_result": last_result_json(row),
        })
    counts = await status_store.rollout_counts(
        conn, set_id, (epoch, target.generation, target.content_sha256),
        (epoch, baseline.generation, baseline.content_sha256) if baseline else (None, None, None),
    )
    promote_after = rollout.gate_since + timedelta(seconds=rollout.soak_seconds) if rollout.gate_since else None
    return {
        "id": str(rollout.id),
        "set_id": str(set_id),
        "state": rollout.state,
        "mode": rollout.mode,
        "version": rollout.version,
        "target": {"generation": target.generation, "content_sha256": target.content_sha256.hex(), "kind": target.kind,
                   "rollback_of": target.rollback_of},
        "baseline": {"generation": baseline.generation, "content_sha256": baseline.content_sha256.hex()} if baseline else None,
        "soak_seconds": rollout.soak_seconds,
        "gate_since": _iso(rollout.gate_since),
        "promote_after": _iso(promote_after),
        "created_by": rollout.created_by,
        "created_at": utc_iso(rollout.created_at),
        "promoted_by": rollout.promoted_by,
        "promoted_at": _iso(rollout.promoted_at),
        "halted_by": rollout.halted_by,
        "ended_at": _iso(rollout.ended_at),
        "halt_reason": rollout.halt_reason or [],
        "cohort": cohort,
        "counts": counts,
    }


@router.get("/deployment-sets/{set_id}/rollouts")
async def list_rollouts(
    request: Request,
    access: SetAccess = Depends(set_access("viewer")),
    before: int | None = Query(None, ge=1, le=BIGINT_MAX),
    limit: int = Query(PAGE_DEFAULT, ge=1, le=PAGE_MAX),
) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        # One row more than asked, to know whether an older page exists.
        fetched = await rollouts_store.page(conn, access.deployment_set.id, before, limit + 1)
    rollouts = fetched[:limit]
    return {
        "items": [summary_json(r) for r in rollouts],
        "next_before": rollouts[-1].target_generation if len(fetched) > limit else None,
    }


@router.get("/deployment-sets/{set_id}/rollouts/{rollout_id}")
async def get_rollout(request: Request, rollout_id: str, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    parsed = parse_rollout_id(rollout_id)
    async with get_services(request).db.connection() as conn, conn.transaction():
        # One snapshot, so the cohort and the counts agree with the rollout row.
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        rollout = await rollouts_store.get(conn, access.deployment_set.id, parsed)
        if rollout is None:
            raise not_found()
        body = await detail_json(conn, rollout)
    return JSONResponse(body, headers={"ETag": f'"{rollout.version}"'})


async def _transition(request: Request, access: SetAccess, rollout_id: str, action: str) -> JSONResponse:
    """`rollout.promote` (forced, admin) or `rollout.halt` (manual, publisher)."""
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, action)
    async with audited(services.db, entry):
        expected = parse_if_match(if_match_of(request))
        parsed = parse_rollout_id(rollout_id)
        entry.details["rollout_id"] = str(parsed)
        async with services.db.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            try:
                rollout = await rollouts_store.lock(conn, set_id, parsed)
            except psycopg.errors.LockNotAvailable:
                raise Problem(503, "set_busy", "Another change holds this rollout.", headers={"Retry-After": "1"}) from None
            if rollout is None:
                raise not_found()
            if rollout.version != expected:
                raise Problem(412, "version_conflict", "The rollout changed.", headers={"ETag": f'"{rollout.version}"'})
            allowed = plan.PROMOTABLE_STATES if action == "rollout.promote" else plan.HALTABLE_STATES
            if rollout.state not in allowed:
                raise Problem(409, "rollout_not_open", f"A {rollout.state} rollout cannot be changed this way.",
                              state=rollout.state)
            if action == "rollout.promote":
                pins = await secrets_store.pins_of(conn, set_id, rollout.target_generation)
                revoked = await secrets_store.revoked_among(conn, set_id, pins)
                if revoked:
                    raise Problem(
                        409,
                        "secret_revoked",
                        "The revision pins a secret version that has been revoked.",
                        errors=[{"code": "SECRET_REVOKED", "pointer": f"/secrets/{pin.secret_id}", "message": "revoked"} for pin in revoked],
                    )
            previous = rollout.state
            committed = dict(entry.details)
            if action == "rollout.promote":
                rollout = await rollouts_store.promote(conn, set_id, rollout.id, access.caller.subject, allowed)
                committed["forced"] = True
            else:
                reason = {"node_id": None, "code": plan.MANUAL_HALT, "pointer": ""}
                rollout = await rollouts_store.halt(conn, set_id, rollout.id, access.caller.subject, [reason], allowed)
            # The state change is recorded on a copy: if anything below raises, the transaction rolls back and the
            # error row (written from `entry`) must not claim a state that was never committed.
            committed.update(generation=rollout.target_generation, previous_state=previous, state=rollout.state)
            await write(conn, replace(entry, details=committed), "ok")
            await conn.execute("SELECT pg_notify(%s, %s)", (outbox_store.CHANNEL, str(set_id)))
            body = await detail_json(conn, rollout)
    log("rollout_state", set_id=set_id, rollout_id=rollout.id, reason="forced" if action == "rollout.promote" else "manual",
        **{"from": previous, "to": rollout.state})
    return JSONResponse(body, headers={"ETag": f'"{rollout.version}"'})


@router.post("/deployment-sets/{set_id}/rollouts/{rollout_id}/promote")
async def promote(request: Request, rollout_id: str, access: SetAccess = Depends(set_access("admin", "rollout.promote"))) -> JSONResponse:
    return await _transition(request, access, rollout_id, "rollout.promote")


@router.post("/deployment-sets/{set_id}/rollouts/{rollout_id}/halt")
async def halt(request: Request, rollout_id: str, access: SetAccess = Depends(set_access("publisher", "rollout.halt"))) -> JSONResponse:
    return await _transition(request, access, rollout_id, "rollout.halt")
