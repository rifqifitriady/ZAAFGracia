"""FastAPI application factory, the request middleware and the read endpoints (spec §2, §8).

Startup (lifespan), in order: read `gatewayd --version` (fails startup if gatewayd cannot run), open
the pool (fails startup if PostgreSQL is unreachable within 10 s), fetch discovery and JWKS (an IdP
outage is not fatal: readiness reports `idp_unavailable` until a fetch succeeds).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gateway_control import credential_api, nodes, publish, rbac, rollouts, secret_api, set_policy, validate
from gateway_control.audit import AuditEntry, audited, write
from gateway_control.auth import KeyCache, TokenVerifier
from gateway_control.logs import log
from gateway_control.problems import BIGINT_MAX, CLEAN_TEXT_PATTERN, MAX_BODY_BYTES, Problem, install_problem_handlers, problem_response, read_json
from gateway_control.publish import revision_json
from gateway_control.rbac import Caller, SetAccess, current_caller, forbidden, meets, set_access
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.services import Services, get_services
from gateway_control.settings import SET_NAME_RE, Settings, load_keks
from gateway_control.store import audit as audit_store
from gateway_control.store import revisions as revisions_store
from gateway_control.store import sets as sets_store
from gateway_control.store.pool import Database, utc_iso
from gateway_control.validate import GatewaydRunner, Validator

SECURITY_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class RequestContext:
    """Outermost middleware: request id, security headers, Content-Length cap, the request log and
    a generic 500 for anything unhandled (so even that response carries the headers)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state: dict[str, Any] = scope.setdefault("state", {})
        state["request_id"] = str(uuid.uuid4())
        started = time.monotonic()
        response: dict[str, Any] = {"status": 500, "started": False}

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                response["status"], response["started"] = message["status"], True
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = state["request_id"]
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        try:
            if _content_length(scope) > MAX_BODY_BYTES:
                too_large = Problem(413, "payload_too_large", "The request body is larger than 4 MiB.")
                await problem_response(state, too_large)(scope, receive, send_with_headers)
            else:
                await self.app(scope, receive, send_with_headers)
        except Exception as error:
            log("unhandled_exception", level="error", request_id=state["request_id"], reason=type(error).__qualname__)
            if not response["started"]:
                await problem_response(state, Problem(500, "internal", "Internal server error."))(scope, receive, send_with_headers)
        finally:
            route = scope.get("route")
            log(
                "request",
                request_id=state["request_id"],
                method=scope["method"],
                route=getattr(route, "path", None),
                status=response["status"],
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                actor=state.get("actor"),
                set_id=state.get("set_id"),
                code=state.get("problem_code"),
            )


def _content_length(scope: Scope) -> int:
    for name, value in scope["headers"]:
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return 0
    return 0


def create_app(
    settings: Settings,
    *,
    clock: Callable[[], float] = time.monotonic,
    runner: GatewaydRunner | None = None,
) -> FastAPI:
    keys = KeyCache(settings.oidc, clock=clock)
    services = Services(
        settings=settings,
        db=Database(settings.dsn),
        keys=keys,
        verifier=TokenVerifier(settings.oidc, keys),
        validator=Validator(runner or GatewaydRunner(settings.gatewayd)),
    )
    if settings.secrets is not None:
        services.key_wrap = FileKeyWrap(load_keks(settings.secrets), settings.secrets.active)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        services.gatewayd_version = await services.validator.runner.version()
        await services.db.open()
        try:
            await services.keys.refresh()
            yield
        finally:
            await services.db.close()

    app = FastAPI(title="ZAAF Gracia control plane", lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)
    app.state.services = services
    install_problem_handlers(app)
    app.add_middleware(RequestContext)
    app.add_api_route("/health/live", health_live, methods=["GET"])
    app.add_api_route("/health/ready", health_ready, methods=["GET"])
    app.include_router(router)
    app.include_router(rbac.router)
    app.include_router(publish.router)
    app.include_router(validate.router)
    app.include_router(nodes.router)
    app.include_router(set_policy.router)
    app.include_router(rollouts.router)
    app.include_router(secret_api.router)
    app.include_router(credential_api.router)
    return app


async def health_live() -> dict[str, str]:
    return {"status": "live"}


async def health_ready(request: Request) -> JSONResponse:
    services = get_services(request)
    reasons = []
    if not await services.db.ping():
        reasons.append("database_unavailable")
    if not await services.keys.ensure_ready():
        reasons.append("idp_unavailable")
    if reasons:
        return JSONResponse({"status": "not_ready", "reasons": reasons}, status_code=503)
    return JSONResponse({"status": "ready"})


# --- /api/v1 read endpoints and set creation -----------------------------------------------------

router = APIRouter(prefix="/api/v1")


@router.get("/me")
async def me(request: Request, caller: Caller = Depends(current_caller)) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        every_set = await sets_store.all_sets(conn)
    return {
        "issuer": caller.principal.issuer,
        "subject": caller.subject,
        "global_role": caller.global_role(),
        "set_roles": [{"set_id": str(s.id), "name": s.name, "role": caller.role_on(s)} for s in every_set],
    }


class CreateSetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=SET_NAME_RE.pattern)


def _set_json(summary: sets_store.SetSummary) -> dict[str, Any]:
    return {
        "id": str(summary.id),
        "name": summary.name,
        "created_at": utc_iso(summary.created_at),
        "generation": summary.generation,
        "draft_version": summary.draft_version,
    }


@router.get("/deployment-sets")
async def list_sets(request: Request, caller: Caller = Depends(current_caller)) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        summaries = await sets_store.summaries(conn)
    visible = [s for s in summaries if meets(caller.role_on(s), "viewer")]
    return {"items": [_set_json(s) for s in visible]}


@router.post("/deployment-sets", status_code=201)
async def create_set(request: Request, caller: Caller = Depends(current_caller)) -> JSONResponse:
    services = get_services(request)
    body = await read_json(request, CreateSetBody)
    entry = AuditEntry(caller.subject, caller.global_role(), "deployment_set.create", None, request.state.request_id, {"name": body.name})
    async with audited(services.db, entry):
        if caller.global_role() != "admin":
            raise forbidden("admin")
        try:
            async with services.db.connection() as conn, conn.transaction():
                created = await sets_store.create(conn, body.name)
                await write(conn, replace(entry, set_id=created.id), "ok")
        except psycopg.errors.UniqueViolation:
            raise Problem(409, "deployment_set_exists", "A deployment set with this name exists.") from None
    request.state.set_id = str(created.id)
    summary = sets_store.SetSummary(created.id, created.name, created.created_at, 0, 0)
    return JSONResponse(_set_json(summary), status_code=201, headers={"Location": f"/api/v1/deployment-sets/{created.id}"})


@router.get("/deployment-sets/{set_id}")
async def get_set(request: Request, access: SetAccess = Depends(set_access("viewer"))) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        summary = await sets_store.summary(conn, access.deployment_set.id)
    assert summary is not None
    return _set_json(summary)


@router.get("/audit")
async def list_audit(
    request: Request,
    caller: Caller = Depends(current_caller),
    set_id: UUID | None = None,
    action: str | None = Query(None, max_length=64, pattern=CLEAN_TEXT_PATTERN),
    actor: str | None = Query(None, max_length=255, pattern=CLEAN_TEXT_PATTERN),
    result: str | None = Query(None, max_length=16, pattern=CLEAN_TEXT_PATTERN),
    before: int | None = Query(None, ge=1, le=BIGINT_MAX),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        if caller.global_role() is not None:
            visible: list[UUID] | None = None
        else:
            visible = [s.id for s in await sets_store.all_sets(conn) if caller.role_on(s) is not None]
            if not visible:
                raise forbidden("viewer")
        rows = await audit_store.query(
            conn, visible_sets=visible, set_id=set_id, action=action, actor=actor, result=result, before=before, limit=limit
        )
    items = [
        {
            "id": row.id,
            "ts": utc_iso(row.ts),
            "actor": row.actor,
            "role": row.role,
            "action": row.action,
            "set_id": str(row.set_id) if row.set_id else None,
            "result": row.result,
            "request_id": str(row.request_id),
            "details": row.details,
        }
        for row in rows
    ]
    return {"items": items, "next_before": items[-1]["id"] if len(items) == limit else None}


@router.get("/deployment-sets/{set_id}/revisions")
async def list_revisions(
    request: Request,
    access: SetAccess = Depends(set_access("viewer")),
    before: int | None = Query(None, ge=1, le=BIGINT_MAX),
    limit: int = Query(50, ge=1, le=200),
) -> JSONResponse:
    set_id = access.deployment_set.id
    async with get_services(request).db.connection() as conn, conn.transaction():
        # One snapshot for both reads, so the ETag and the page agree when a publish commits between them.
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        generation = await revisions_store.current_generation(conn, set_id)
        rows = await revisions_store.page(conn, set_id, before, limit)
    next_before = rows[-1].generation if len(rows) == limit and rows[-1].generation > 1 else None
    body = {"items": [revision_json(r) for r in rows], "next_before": next_before}
    return JSONResponse(body, headers={"ETag": f'"{generation}"'})


@router.get("/deployment-sets/{set_id}/revisions/{generation}")
async def get_revision(
    request: Request, generation: int = Path(ge=1, le=BIGINT_MAX), access: SetAccess = Depends(set_access("viewer"))
) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        revision = await revisions_store.get(conn, access.deployment_set.id, generation)
    if revision is None:
        raise Problem(404, "revision_not_found", "Revision not found.")
    return revision_json(revision)
