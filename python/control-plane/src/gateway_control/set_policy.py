"""The deployment set's rollout policy (C3 spec §7.1): `GET` (viewer) and `PUT` (admin on the set,
`If-Match` on the policy version) `/api/v1/deployment-sets/{id}/policy`.

`canary_soak_seconds` (0-86,400) is how long the canary gate must hold before an automatic
promotion; `max_stale_seconds` (null, or 1800-31,536,000) is the staleness limit stored on every
revision published after the change. Both are required on `PUT`; `null` means no limit.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from gateway_control.audit import audited, write
from gateway_control.problems import Problem, if_match_of, parse_if_match, read_json
from gateway_control.rbac import SetAccess, set_access
from gateway_control.services import get_services
from gateway_control.store import set_policies as policies_store
from gateway_control.store.pool import utc_iso

SOAK_MAX_SECONDS = 86_400
STALE_MIN_SECONDS = 1_800
STALE_MAX_SECONDS = 31_536_000

router = APIRouter(prefix="/api/v1")


class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Strict JSON integers; both fields are required, `max_stale_seconds: null` is no limit.
    canary_soak_seconds: int = Field(ge=0, le=SOAK_MAX_SECONDS, strict=True)
    max_stale_seconds: int | None = Field(ge=STALE_MIN_SECONDS, le=STALE_MAX_SECONDS, strict=True)


def policy_json(policy: policies_store.SetPolicy) -> dict[str, Any]:
    return {
        "set_id": str(policy.set_id),
        "canary_soak_seconds": policy.canary_soak_seconds,
        "max_stale_seconds": policy.max_stale_seconds,
        "version": policy.version,
        "updated_by": policy.updated_by,
        "updated_at": utc_iso(policy.updated_at),
    }


@router.get("/deployment-sets/{set_id}/policy")
async def get_policy(request: Request, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    async with get_services(request).db.connection() as conn, conn.transaction():
        policy = await policies_store.get(conn, access.deployment_set.id)
    return JSONResponse(policy_json(policy), headers={"ETag": f'"{policy.version}"'})


@router.put("/deployment-sets/{set_id}/policy")
async def put_policy(request: Request, access: SetAccess = Depends(set_access("admin", "deployment_set.policy_update"))) -> JSONResponse:
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, "deployment_set.policy_update")
    async with audited(services.db, entry):
        expected = parse_if_match(if_match_of(request))
        body = await read_json(request, PolicyBody)
        entry.details.update(canary_soak_seconds=body.canary_soak_seconds, max_stale_seconds=body.max_stale_seconds)
        async with services.db.connection() as conn, conn.transaction():
            policy = await policies_store.update(
                conn, set_id, expected, body.canary_soak_seconds, body.max_stale_seconds, access.caller.subject
            )
            if policy is None:
                current = await policies_store.get(conn, set_id)
                raise Problem(412, "version_conflict", "The policy changed.", headers={"ETag": f'"{current.version}"'})
            await write(conn, entry, "ok")
    return JSONResponse(policy_json(policy), headers={"ETag": f'"{policy.version}"'})
