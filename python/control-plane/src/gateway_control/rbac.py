"""Roles and their checks (spec §4) and the role-assignment API (spec §8).

Effective role on a set = max(global claim role, claim role for the set's name, global override,
override for the set). Overrides can raise, never lower, an IdP role. Roles are resolved on every
request. Check order: 401 (token) -> 404 unknown set -> 403 with `required_role`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from gateway_control.audit import AuditEntry, audited, write
from gateway_control.auth import Principal, require_principal
from gateway_control.logs import log
from gateway_control.problems import CLEAN_TEXT_PATTERN, Problem, read_json
from gateway_control.services import get_services
from gateway_control.settings import ROLES
from gateway_control.store import roles as roles_store
from gateway_control.store import sets as sets_store
from gateway_control.store.pool import utc_iso
from gateway_control.store.sets import DeploymentSet, SetSummary

ROLE_RANK = {role: rank for rank, role in enumerate(ROLES, start=1)}


def max_role(*roles: str | None) -> str | None:
    present = [role for role in roles if role is not None]
    return max(present, key=ROLE_RANK.__getitem__) if present else None


def meets(role: str | None, required: str) -> bool:
    return role is not None and ROLE_RANK[role] >= ROLE_RANK[required]


def claim_values(claims: dict[str, Any], path: tuple[str, ...], *, request_id: str = "") -> tuple[str, ...]:
    """The string values at `path`. A missing claim gives none; any shape other than a string or an
    array of strings gives none and logs `role_claim_invalid`."""
    value: Any = claims
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return ()
        value = value[key]
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    log("role_claim_invalid", level="warn", request_id=request_id)
    return ()


def mapped_role(values: tuple[str, ...], mapping: dict[str, str]) -> str | None:
    return max_role(*(mapping[value] for value in values if value in mapping))


@dataclass(frozen=True)
class Caller:
    principal: Principal
    claim_values: tuple[str, ...]
    overrides: dict[UUID | None, str]
    global_mapping: dict[str, str]
    set_mappings: dict[str, dict[str, str]]

    @property
    def subject(self) -> str:
        return self.principal.subject

    def global_role(self) -> str | None:
        return max_role(mapped_role(self.claim_values, self.global_mapping), self.overrides.get(None))

    def role_on(self, deployment_set: DeploymentSet | SetSummary) -> str | None:
        return max_role(
            self.global_role(),
            mapped_role(self.claim_values, self.set_mappings.get(deployment_set.name, {})),
            self.overrides.get(deployment_set.id),
        )


async def current_caller(request: Request, principal: Principal = Depends(require_principal)) -> Caller:
    services = get_services(request)
    async with services.db.connection() as conn, conn.transaction():
        overrides = await roles_store.overrides_for(conn, principal.subject)
    settings = services.settings
    values = claim_values(principal.claims, settings.oidc.role_claim, request_id=request.state.request_id)
    return Caller(principal, values, overrides, settings.global_roles, settings.set_roles)


def forbidden(required: str) -> Problem:
    return Problem(403, "forbidden", "Your role does not allow this.", required_role=required)


# --- set access --------------------------------------------------------------------------------


def parse_set_id(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise Problem(404, "deployment_set_not_found", "Deployment set not found.") from None


async def load_set(request: Request, set_id: UUID) -> DeploymentSet:
    async with get_services(request).db.connection() as conn, conn.transaction():
        deployment_set = await sets_store.get(conn, set_id)
    if deployment_set is None:
        raise Problem(404, "deployment_set_not_found", "Deployment set not found.")
    request.state.set_id = str(deployment_set.id)
    return deployment_set


@dataclass(frozen=True)
class SetAccess:
    caller: Caller
    deployment_set: DeploymentSet
    role: str | None

    def audit_entry(self, request: Request, action: str) -> AuditEntry:
        return AuditEntry(self.caller.subject, self.role, action, self.deployment_set.id, request.state.request_id)


def set_access(required: str, action: str | None = None) -> Callable[..., Awaitable[SetAccess]]:
    """Dependency for /deployment-sets/{set_id}/...: 404, then 403 (audited when `action` is set)."""

    async def dependency(request: Request, set_id: str, caller: Caller = Depends(current_caller)) -> SetAccess:
        deployment_set = await load_set(request, parse_set_id(set_id))
        access = SetAccess(caller, deployment_set, caller.role_on(deployment_set))
        if not meets(access.role, required):
            problem = forbidden(required)
            if action is not None:
                async with audited(get_services(request).db, access.audit_entry(request, action)):
                    raise problem
            raise problem
        return access

    return dependency


# --- role-assignment API -------------------------------------------------------------------------

router = APIRouter(prefix="/api/v1")


class AssignmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=255, pattern=CLEAN_TEXT_PATTERN)
    set_id: UUID | None
    role: Literal["viewer", "editor", "publisher", "admin"]


def _assignment_json(row: roles_store.Assignment) -> dict[str, Any]:
    return {
        "subject": row.subject,
        "set_id": str(row.set_id) if row.set_id else None,
        "role": row.role,
        "granted_by": row.granted_by,
        "ts": utc_iso(row.ts),
    }


async def _scope_role(request: Request, caller: Caller, set_id: UUID | None) -> tuple[DeploymentSet | None, str | None]:
    """The caller's effective role in a scope: global (set_id None) or one set (404 if unknown)."""
    if set_id is None:
        return None, caller.global_role()
    deployment_set = await load_set(request, set_id)
    return deployment_set, caller.role_on(deployment_set)


@router.get("/role-assignments")
async def list_assignments(
    request: Request,
    caller: Caller = Depends(current_caller),
    subject: str | None = Query(None, min_length=1, max_length=255, pattern=CLEAN_TEXT_PATTERN),
    set_id: UUID | None = None,
) -> dict[str, Any]:
    services = get_services(request)
    async with services.db.connection() as conn, conn.transaction():
        every_set = {s.id: s for s in await sets_store.all_sets(conn)}
        rows = await roles_store.find(conn, subject, set_id)
    global_admin = caller.global_role() == "admin"
    admin_sets = {sid for sid, s in every_set.items() if caller.role_on(s) == "admin"}
    if not global_admin and not admin_sets:
        raise forbidden("admin")
    visible = [row for row in rows if (global_admin if row.set_id is None else row.set_id in admin_sets)]
    return {"items": [_assignment_json(row) for row in visible]}


@router.put("/role-assignments")
async def put_assignment(request: Request, caller: Caller = Depends(current_caller)) -> dict[str, Any]:
    services = get_services(request)
    body = await read_json(request, AssignmentBody)
    _, scope_role = await _scope_role(request, caller, body.set_id)
    entry = AuditEntry(caller.subject, scope_role, "role_assignment.put", body.set_id, request.state.request_id,
                       {"subject": body.subject, "role": body.role})
    async with audited(services.db, entry):
        if scope_role != "admin":
            raise forbidden("admin")
        async with services.db.connection() as conn, conn.transaction():
            row, previous = await roles_store.upsert(conn, body.subject, body.set_id, body.role, caller.subject)
            entry.details["previous_role"] = previous
            await write(conn, entry, "ok")
    return _assignment_json(row)


@router.delete("/role-assignments", status_code=204)
async def delete_assignment(
    request: Request,
    caller: Caller = Depends(current_caller),
    subject: str = Query(min_length=1, max_length=255, pattern=CLEAN_TEXT_PATTERN),
    set_id: UUID | None = None,
) -> Response:
    services = get_services(request)
    _, scope_role = await _scope_role(request, caller, set_id)
    entry = AuditEntry(caller.subject, scope_role, "role_assignment.delete", set_id, request.state.request_id, {"subject": subject})
    async with audited(services.db, entry):
        if scope_role != "admin":
            raise forbidden("admin")
        async with services.db.connection() as conn, conn.transaction():
            previous = await roles_store.delete(conn, subject, set_id)
            if previous is None:
                raise Problem(404, "role_assignment_not_found", "Role assignment not found.")
            entry.details["previous_role"] = previous
            await write(conn, entry, "ok")
    return Response(status_code=204)
