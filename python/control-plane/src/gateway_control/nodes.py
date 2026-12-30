"""Node registry, fencing and the nodes view (C2 spec §9).

`/node-identities` maps a node id (the certificate's `zaaf://node/<id>` SAN) to a deployment set.
Only a global admin registers a node; admins of its set read, describe and delete it. Every change
is audited. `POST .../fence` raises a set's
epoch so restored history wins over what nodes run. `GET .../nodes` shows per-node convergence.

C3 (§7.1, §11): a registration carries a `canary` flag, which applies from the next rollout. `/nodes`
shows the newest rollout, each node's own desired revision (`plan.desired_generation`), whether it is
in the open rollout's cohort, and when a disconnected node's limit runs out (`stale_after`).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from gateway_control import plan
from gateway_control.audit import AuditEntry, audited, write
from gateway_control.problems import Problem, read_json
from gateway_control.rbac import Caller, SetAccess, current_caller, forbidden, load_set, set_access
from gateway_control.services import get_services
from gateway_control.store import credentials as credentials_store
from gateway_control.store import epochs as epochs_store
from gateway_control.store import node_identities as identities_store
from gateway_control.store import node_status as status_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store import revisions as revisions_store
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store import sets as sets_store
from gateway_control.store.pool import utc_iso

NODE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
# Free text: no control characters.
DESCRIPTION_PATTERN = r"^[^\x00-\x1f\x7f]*$"
PAGE_DEFAULT = 100
PAGE_MAX = 500

router = APIRouter(prefix="/api/v1")


class CreateIdentityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_id: str = Field(pattern=NODE_ID_PATTERN)
    set_id: UUID
    description: str | None = Field(None, max_length=256, pattern=DESCRIPTION_PATTERN)
    canary: StrictBool = False


class UpdateIdentityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    set_id: UUID
    description: str | None = Field(max_length=256, pattern=DESCRIPTION_PATTERN)
    canary: StrictBool = False  # omitted keeps the flag (`model_fields_set`); null is refused

    def canary_change(self) -> bool | None:
        return self.canary if "canary" in self.model_fields_set else None


def identity_json(identity: identities_store.NodeIdentity) -> dict[str, Any]:
    return {
        "node_id": identity.node_id,
        "set_id": str(identity.set_id),
        "description": identity.description,
        "canary": identity.canary,
        "created_by": identity.created_by,
        "created_at": utc_iso(identity.created_at),
        "updated_by": identity.updated_by,
        "updated_at": utc_iso(identity.updated_at),
    }


def not_found() -> Problem:
    return Problem(404, "node_identity_not_found", "Node identity not found.")


async def _identity_and_role(request: Request, caller: Caller, node_id: str) -> tuple[identities_store.NodeIdentity, str | None]:
    """The registration (404 when unknown) and the caller's role on its set."""
    async with get_services(request).db.connection() as conn, conn.transaction():
        identity = await identities_store.get(conn, node_id)
        if identity is None:
            raise not_found()
        deployment_set = await sets_store.get(conn, identity.set_id)
    assert deployment_set is not None
    request.state.set_id = str(identity.set_id)
    return identity, caller.role_on(deployment_set)


@router.get("/node-identities")
async def list_identities(
    request: Request,
    caller: Caller = Depends(current_caller),
    set_id: UUID | None = None,
    after: str | None = Query(None, pattern=NODE_ID_PATTERN),
    limit: int = Query(PAGE_DEFAULT, ge=1, le=PAGE_MAX),
) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        every_set = await sets_store.all_sets(conn)
        if set_id is not None:
            target = next((s for s in every_set if s.id == set_id), None)
            if target is None:
                raise Problem(404, "deployment_set_not_found", "Deployment set not found.")
            if caller.role_on(target) != "admin":
                raise forbidden("admin")
            visible = [set_id]
        else:
            visible = [s.id for s in every_set if caller.role_on(s) == "admin"]
            if not visible:
                raise forbidden("admin")
        rows = await identities_store.page(conn, visible, after, limit)
    return {"items": [identity_json(r) for r in rows], "next_after": rows[-1].node_id if len(rows) == limit else None}


@router.post("/node-identities", status_code=201)
async def create_identity(request: Request, caller: Caller = Depends(current_caller)) -> JSONResponse:
    services = get_services(request)
    body = await read_json(request, CreateIdentityBody)
    deployment_set = await load_set(request, body.set_id)
    # Global admins only (owner decision OD1): node ids are one namespace across
    # sets, so binding one to a set decides which set's config that node runs, another team's node
    # included. Set admins keep GET, PUT and DELETE inside their own set.
    role = caller.global_role()
    details = {"node_id": body.node_id, "canary": body.canary}
    entry = AuditEntry(caller.subject, role, "node_identity.create", deployment_set.id, request.state.request_id, details)
    async with audited(services.db, entry):
        if role != "admin":
            raise forbidden("admin")
        try:
            async with services.db.connection() as conn, conn.transaction():
                created = await identities_store.create(
                    conn, body.node_id, body.set_id, body.description, caller.subject, canary=body.canary
                )
                await write(conn, entry, "ok")
        except psycopg.errors.UniqueViolation:
            raise Problem(409, "node_identity_exists", "This node id is already registered.") from None
    location = f"/api/v1/node-identities/{created.node_id}"
    return JSONResponse(identity_json(created), status_code=201, headers={"Location": location})


@router.get("/node-identities/{node_id}")
async def get_identity(
    request: Request, node_id: str = Path(pattern=NODE_ID_PATTERN), caller: Caller = Depends(current_caller)
) -> dict[str, Any]:
    identity, role = await _identity_and_role(request, caller, node_id)
    if role != "admin":
        raise forbidden("admin")
    return identity_json(identity)


@router.put("/node-identities/{node_id}")
async def update_identity(
    request: Request, node_id: str = Path(pattern=NODE_ID_PATTERN), caller: Caller = Depends(current_caller)
) -> dict[str, Any]:
    services = get_services(request)
    body = await read_json(request, UpdateIdentityBody)
    identity, role = await _identity_and_role(request, caller, node_id)
    details = {"node_id": node_id, "canary": body.canary_change()}
    entry = AuditEntry(caller.subject, role, "node_identity.update", identity.set_id, request.state.request_id, details)
    async with audited(services.db, entry):
        if role != "admin":
            raise forbidden("admin")
        if body.set_id != identity.set_id:
            raise Problem(409, "node_identity_set_immutable", "A node's set cannot change; delete and register it again.")
        async with services.db.connection() as conn, conn.transaction():
            updated = await identities_store.update(
                conn, node_id, body.description, caller.subject, set_id=identity.set_id, canary=body.canary_change()
            )
            if updated is None:
                raise not_found()
            await write(conn, entry, "ok")
    return identity_json(updated)


@router.delete("/node-identities/{node_id}", status_code=204)
async def delete_identity(
    request: Request, node_id: str = Path(pattern=NODE_ID_PATTERN), caller: Caller = Depends(current_caller)
) -> Response:
    services = get_services(request)
    identity, role = await _identity_and_role(request, caller, node_id)
    entry = AuditEntry(caller.subject, role, "node_identity.delete", identity.set_id, request.state.request_id, {"node_id": node_id})
    async with audited(services.db, entry):
        if role != "admin":
            raise forbidden("admin")
        async with services.db.connection() as conn, conn.transaction():
            if not await identities_store.delete(conn, node_id, set_id=identity.set_id):
                raise not_found()
            await write(conn, entry, "ok")
    return Response(status_code=204)


@router.post("/deployment-sets/{set_id}/fence")
async def fence(request: Request, access: SetAccess = Depends(set_access("admin", "deployment_set.fence"))) -> dict[str, Any]:
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, "deployment_set.fence")
    async with audited(services.db, entry):
        async with services.db.connection() as conn, conn.transaction():
            # Explicit, as in publish: the epoch is read after the set lock was granted.
            await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            try:
                await sets_store.lock(conn, set_id)
            except psycopg.errors.LockNotAvailable:
                raise Problem(503, "set_busy", "A publish or fence holds this deployment set.", headers={"Retry-After": "1"}) from None
            try:
                fenced = await epochs_store.fence(conn, set_id, access.caller.subject)
            except epochs_store.ReportedEpochOutOfRange as error:
                entry.details["reported_epochs"] = _reporters_json(error.reporters)
                raise Problem(
                    409,
                    "reported_epoch_out_of_range",
                    f"Nodes of this set report an epoch more than {epochs_store.MAX_EPOCH_JUMP} above the current one. "
                    "Delete their registration (which drops what they reported), then fence again.",
                    node_ids=[r.node_id for r in error.reporters],
                ) from None
            except epochs_store.EpochExhausted:
                raise Problem(409, "epoch_exhausted", "This deployment set's epoch cannot be raised any further.") from None
            entry.details.update(epoch=fenced.epoch, previous_epoch=fenced.previous)
            if fenced.reporters:
                entry.details["reported_epochs"] = _reporters_json(fenced.reporters)
            await write(conn, entry, "ok")
            await conn.execute("SELECT pg_notify(%s, %s)", (outbox_store.CHANNEL, str(set_id)))
    return {"set_id": str(set_id), "epoch": fenced.epoch, "previous_epoch": fenced.previous}


def _reporters_json(reporters: list[epochs_store.Reporter]) -> list[dict[str, Any]]:
    """For the fence audit row: the nodes whose reported epoch decided (or refused) the fence."""
    return [{"node_id": r.node_id, "reported_epoch": r.reported_epoch} for r in reporters]


def revision_ref_json(epoch: int | None, generation: int | None, sha: bytes | None) -> dict[str, Any] | None:
    if epoch is None or generation is None or sha is None:
        return None
    return {"epoch": epoch, "generation": generation, "content_sha256": sha.hex()}


def last_result_json(row: status_store.NodeRow | status_store.CohortRow) -> dict[str, Any] | None:
    """C2's `last_result{status, epoch, generation, at, errors[]}`, null before the first result."""
    if row.last_result is None:
        return None
    return {
        "status": row.last_result,
        "epoch": row.last_result_epoch,
        "generation": row.last_result_generation,
        "at": utc_iso(row.last_result_at) if row.last_result_at else None,
        "errors": row.last_errors,
    }


def stale_after(row: status_store.NodeRow) -> str | None:
    """For a disconnected node whose active revision has a limit: max(last_seen_at, disconnected_at)
    + the limit. An estimate; the node's own `stale_at_ms` is authoritative (C3 §11)."""
    if row.connected or row.active_max_stale_seconds is None:
        return None
    last = max((t for t in (row.last_seen_at, row.disconnected_at) if t is not None), default=None)
    if last is None:
        return None
    return utc_iso(last + timedelta(seconds=row.active_max_stale_seconds))


def credential_json(statuses: list[credentials_store.NodeCredentialStatus], generations: dict[str, int]) -> list[dict[str, Any]]:
    """What the node last answered for each key set: the generation it acknowledged, how far behind that is,
    and the code of its last refusal. Never a key, a verifier or a consumer."""
    return [
        {
            "key_set": s.key_set, "epoch": s.epoch, "generation": s.generation, "result": s.result, "error_code": s.error_code,
            "lag": max(0, generations[s.key_set] - s.generation) if s.key_set in generations else None,
            "updated_at": utc_iso(s.updated_at),
        }
        for s in statuses
    ]


def node_json(
    row: status_store.NodeRow, desired: dict[str, Any] | None, *, in_cohort: bool,
    credentials: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """`desired` is the node's own desired revision (null when it has none)."""
    active = revision_ref_json(row.active_epoch, row.active_generation, row.active_sha256)
    return {
        "node_id": row.node_id,
        "description": row.description,
        "canary": row.canary,
        "cohort": in_cohort,
        "connected": row.connected,
        "connected_at": utc_iso(row.connected_at) if row.connected_at else None,
        "last_seen_at": utc_iso(row.last_seen_at) if row.last_seen_at else None,
        "runtime_version": row.runtime_version,
        "capabilities": row.capabilities,
        "compatibility": row.compatibility,
        "missing_capabilities": row.missing_capabilities,
        "certificate": {"serial": row.cert_serial, "not_after": utc_iso(row.cert_not_after) if row.cert_not_after else None},
        "active": active,
        "desired": desired,
        "converged": active is not None and active == desired,
        "stale_after": stale_after(row),
        "held_reason": row.held_reason,
        "last_result": last_result_json(row),
        "credentials": credentials or [],
    }


@router.get("/deployment-sets/{set_id}/nodes")
async def list_nodes(
    request: Request,
    access: SetAccess = Depends(set_access("viewer")),
    after: str | None = Query(None, pattern=NODE_ID_PATTERN),
    limit: int = Query(PAGE_DEFAULT, ge=1, le=PAGE_MAX),
) -> dict[str, Any]:
    set_id = access.deployment_set.id
    async with get_services(request).db.connection() as conn, conn.transaction():
        # One snapshot for desired, rollout, summary and items, so they agree while a publish, a
        # rollout transition or a fence commits.
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        epoch = await epochs_store.get(conn, set_id)
        latest = await revisions_store.latest(conn, set_id)
        sha = latest.content_sha256 if latest else None
        desired = {
            "set_id": str(set_id),
            "epoch": epoch,
            "generation": latest.generation if latest else 0,
            "content_sha256": sha.hex() if sha else None,
        }
        rollout = await rollouts_store.newest(conn, set_id)
        baseline = None
        if rollout is not None and rollout.baseline_generation is not None:
            baseline = await revisions_store.meta(conn, set_id, rollout.baseline_generation)
        cohort = list(rollout.cohort) if rollout is not None and rollout.state in plan.OPEN_STATES else []
        summary = await status_store.summary(
            conn, set_id, epoch,
            target=(latest.generation, sha) if latest else (None, None),
            baseline=(baseline.generation, baseline.content_sha256) if baseline else (None, None),
            everyone=rollout is not None and rollout.state == "promoted",
            cohort=cohort,
        )
        rows = await status_store.page(conn, set_id, after, limit)
        generations = {k.id: k.generation for k in await credentials_store.list_key_sets(conn, set_id)}
        answered = await credentials_store.node_statuses_of(conn, set_id, [r.node_id for r in rows])
    # The desired revision of every node is the rollout's target or its baseline, at the current epoch.
    refs: dict[int, dict[str, Any] | None] = {}
    if latest is not None:
        refs[latest.generation] = revision_ref_json(epoch, latest.generation, sha)
    if baseline is not None:
        refs[baseline.generation] = revision_ref_json(epoch, baseline.generation, baseline.content_sha256)
    view = rollout.view() if rollout is not None else None
    items = []
    for row in rows:
        generation = plan.desired_generation(view, row.node_id)
        own = refs.get(generation) if generation is not None else None
        items.append(node_json(row, own, in_cohort=row.node_id in cohort, credentials=credential_json(answered.get(row.node_id, []), generations)))
    return {
        "desired": desired,
        "rollout": {
            "id": str(rollout.id), "state": rollout.state, "mode": rollout.mode,
            "target_generation": rollout.target_generation, "baseline_generation": rollout.baseline_generation,
        } if rollout is not None else None,
        "summary": summary,
        "items": items,
        "next_after": rows[-1].node_id if len(rows) == limit else None,
    }
