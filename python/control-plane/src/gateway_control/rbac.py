"""Roles and their checks (spec §4).

Effective role on a set = max(global claim role, claim role for the set's name, global override,
override for the set). Overrides can raise, never lower, an IdP role. Roles are resolved on every
request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi import Depends, Request

from gateway_control.auth import Principal, require_principal
from gateway_control.logs import log
from gateway_control.problems import Problem
from gateway_control.services import get_services
from gateway_control.settings import ROLES
from gateway_control.store import roles as roles_store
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
