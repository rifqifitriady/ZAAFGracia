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
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gateway_control.auth import KeyCache, TokenVerifier
from gateway_control.logs import log
from gateway_control.problems import MAX_BODY_BYTES, Problem, install_problem_handlers, problem_response
from gateway_control.rbac import Caller, current_caller
from gateway_control.services import Services, get_services
from gateway_control.settings import Settings
from gateway_control.store import sets as sets_store
from gateway_control.store.pool import Database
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
