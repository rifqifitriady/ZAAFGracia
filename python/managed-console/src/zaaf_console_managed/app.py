"""The FastAPI application: sign-in and sign-out, the session endpoint, health, the allow-list
forwarder and the built SPA, all on one origin (spec §5).

What this layer decides, because the pieces below it do not: which session a request belongs to, the
per-session CSRF token on every non-GET request (the middleware checks `Origin`, `Host` and the
`X-ZAAF-Console` header), the session cookie after the forwarder ended a session, and what counts as
activity for the idle timer.
"""

from __future__ import annotations

import hmac
import math
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx2
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from zaaf_console_managed.forward import ALLOW_LIST, ControlPlane, Route
from zaaf_console_managed.logs import log
from zaaf_console_managed.oidc import IdpRejected, IdpUnavailable, IdTokenInvalid, OidcClient, pkce_challenge
from zaaf_console_managed.problems import Problem, install_problem_handlers
from zaaf_console_managed.ratelimit import ClientRateLimit, client_key
from zaaf_console_managed.security import SAFE_METHODS, ConsoleSecurity
from zaaf_console_managed.sessions import LoginStore, Session, SessionStore, TooManySessions
from zaaf_console_managed.settings import Settings
from zaaf_console_managed.static import mount_static

LOGIN_URL = "/auth/login"
LOGIN_COOKIE_SECONDS = 600
# U3m-c turns this into `step_up.window_seconds`; until then it is only reported.
STEP_UP_WINDOW_SECONDS = 600
# Every method the route layer takes: the allow-list answers 404 for the ones it does not list, so the
# framework's own 405 never describes what exists under /api/managed. OPTIONS never gets this far (the
# security middleware refuses it) and CONNECT is an absolute-form target, which it refuses too.
MANAGED_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "TRACE"]
MANAGED_PREFIX = "/api/managed"
POLL_HEADER = "x-zaaf-poll"  # `1` on the SPA's background polls: they do not count as activity
# The fixed codes of `/signin?error=` (the SPA has the copy; IdP text is never echoed).
SIGNIN_ERRORS = ("state_invalid", "idp_unavailable", "login_cancelled", "access_denied", "login_failed", "too_many_sessions")


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class Services:
    def __init__(
        self, settings: Settings, oidc: OidcClient, sessions: SessionStore, logins: LoginStore, plane: ControlPlane,
        login_limit: ClientRateLimit,
    ) -> None:
        self.settings = settings
        self.login_limit = login_limit
        self.oidc = oidc
        self.sessions = sessions
        self.logins = logins
        self.plane = plane
        prefix = "__Host-" if settings.secure else ""
        self.session_cookie = f"{prefix}zaaf_session"
        self.login_cookie = f"{prefix}zaaf_login"


def create_app(
    settings: Settings,
    *,
    clock: Callable[[], float] = time.time,
    routes: Sequence[Route] = ALLOW_LIST,
    plane_transport: httpx2.AsyncBaseTransport | None = None,
) -> FastAPI:
    oidc = OidcClient(
        settings.oidc,
        redirect_uri=settings.redirect_uri,
        post_logout_redirect_uri=settings.public_origin + "/",
        client_secret=settings.read_client_secret(),
        clock=clock,
    )
    services = Services(
        settings, oidc, SessionStore(settings.session, clock), LoginStore(clock),
        ControlPlane(settings, oidc, routes=routes, transport=plane_transport, clock=clock),
        ClientRateLimit(clock=clock),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await services.plane.close()

    app = FastAPI(title="ZAAF Gracia managed console", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.services = services
    install_problem_handlers(app)
    app.add_middleware(ConsoleSecurity, settings=settings)

    def signed_in(request: Request, *, with_mode: bool = False) -> Session:
        """The live session for this request, without marking it as used (the caller decides whether
        the request counts as activity). Every non-GET request must also carry the session's CSRF token."""
        extras: dict[str, Any] = {"mode": "managed", "login_url": LOGIN_URL} if with_mode else {}
        cookie = request.cookies.get(services.session_cookie)
        if cookie is None:
            raise Problem(401, "unauthenticated", "Sign in to continue.", **extras)
        session = services.sessions.get(cookie, touch=False)
        if session is None:
            raise Problem(401, "session_expired", "Your session ended. Sign in again.", **extras)
        request.state.subject = session.subject
        if request.method not in SAFE_METHODS and not hmac.compare_digest(
            request.headers.get("x-csrf-token", "").encode(), session.csrf_token.encode()
        ):
            raise Problem(403, "csrf_invalid", "The CSRF token is missing or wrong. Reload the page.")
        return session

    def mark_activity(request: Request, session: Session) -> None:
        """Restarts the idle timer, unless the request is one of the SPA's background polls (spec D3, D14):
        a visible tab polls every few seconds and would otherwise keep a session alive for the whole 8 h.
        Only a GET can be a poll; the user's own calls and every mutation never carry the mark."""
        if not (request.method == "GET" and request.headers.get(POLL_HEADER) == "1"):
            services.sessions.touch(session)

    def clear(response: Response, name: str, *, samesite: str) -> None:
        response.delete_cookie(name, path="/", secure=settings.secure, httponly=True, samesite=samesite)  # type: ignore[arg-type]

    def sign_in_failed(request: Request, code: str, reason: str) -> Response:
        # The browser sees only `code`. The log gets a fixed `reason` (a check that failed, or an exception class
        # name), so an operator can tell a wrong client secret from a wrong audience. Never a token, code,
        # state, nonce or anything the IdP or the browser sent.
        log("sign_in_failed", level="warn", request_id=getattr(request.state, "request_id", None), code=code, reason=reason)
        response = RedirectResponse(f"/signin?error={code}", status_code=302)
        clear(response, services.login_cookie, samesite="lax")
        return response

    # --- sign-in -----------------------------------------------------------------------------------

    @app.get("/auth/login", include_in_schema=False)
    async def login(request: Request) -> Response:
        # First of all: a pending login is created before the IdP is asked, so a flood would push genuine
        # pending logins out of the store. A refused start creates nothing and asks nobody anything.
        wait = services.login_limit.take(client_key(request.client.host if request.client else None))
        if wait > 0:
            raise Problem(429, "console_busy", "Too many sign-in attempts. Try again in a moment.",
                          headers={"Retry-After": str(math.ceil(wait))})
        pending = services.logins.create(request.query_params.get("return"))  # the store keeps only a safe path
        try:
            url = await oidc.authorization_url(state=pending.state, nonce=pending.nonce, challenge=pkce_challenge(pending.verifier))
        except IdpUnavailable:
            return sign_in_failed(request, "idp_unavailable", "IdpUnavailable")
        response = RedirectResponse(url, status_code=302)
        response.set_cookie(
            services.login_cookie, pending.binder, max_age=LOGIN_COOKIE_SECONDS, path="/", secure=settings.secure,
            httponly=True, samesite="lax",
        )
        return response

    @app.get("/auth/callback", include_in_schema=False)
    async def callback(request: Request) -> Response:
        query = request.query_params
        binder = request.cookies.get(services.login_cookie)
        state = query.get("state", "")
        pending = services.logins.take(state) if state else None  # used up whatever happens next
        if "error" in query:
            denied = query["error"] == "access_denied"
            return sign_in_failed(request, "access_denied" if denied else "login_cancelled", "access_denied" if denied else "idp_error")
        if pending is None:
            return sign_in_failed(request, "state_invalid", "state_unknown")
        if binder is None:
            return sign_in_failed(request, "state_invalid", "login_cookie_missing")
        if not hmac.compare_digest(binder.encode(), pending.binder.encode()):
            return sign_in_failed(request, "state_invalid", "login_cookie_mismatch")
        if "iss" in query and query["iss"] != settings.oidc.issuer:
            return sign_in_failed(request, "state_invalid", "iss_mismatch")
        if not query.get("code"):
            return sign_in_failed(request, "state_invalid", "code_missing")
        try:
            tokens, identity = await oidc.exchange_code(query["code"], pending.verifier, pending.nonce)
        except IdpUnavailable:
            return sign_in_failed(request, "idp_unavailable", "IdpUnavailable")
        except IdpRejected:
            return sign_in_failed(request, "login_failed", "IdpRejected")
        except IdTokenInvalid as error:
            return sign_in_failed(request, "login_failed", f"id_token_{error.reason}")
        # A new sign-in never reuses a session id. The browser sends the old session cookie only when the IdP is
        # on the same site as the console (the cookie is SameSite=Strict, so a cross-site redirect back from the
        # IdP carries none): then the old session is deleted here. Otherwise it ends by its idle timeout.
        previous = request.cookies.get(services.session_cookie)
        if previous is not None:
            services.sessions.delete(previous)
        try:
            session = services.sessions.create(identity, tokens)
        except TooManySessions:
            return sign_in_failed(request, "too_many_sessions", "TooManySessions")
        response = RedirectResponse(pending.return_path, status_code=302)
        response.set_cookie(
            services.session_cookie, session.id, max_age=settings.session.absolute_seconds, path="/", secure=settings.secure,
            httponly=True, samesite="strict",
        )
        clear(response, services.login_cookie, samesite="lax")
        return response

    # --- the session --------------------------------------------------------------------------------

    @app.get("/api/auth/session", include_in_schema=False)
    async def get_session(request: Request) -> dict[str, Any]:
        session = signed_in(request, with_mode=True)
        mark_activity(request, session)
        absolute_end = session.created_at + settings.session.absolute_seconds
        return {
            "subject": session.subject,
            "display": session.display,
            "csrf_token": session.csrf_token,
            "expires_at": _iso(absolute_end),
            "idle_expires_at": _iso(min(session.last_seen + settings.session.idle_seconds, absolute_end)),
            "step_up_until": _iso(session.authenticated_at + STEP_UP_WINDOW_SECONDS),
        }

    @app.post("/api/auth/logout", include_in_schema=False)
    async def logout(request: Request) -> Response:
        """Idempotent: without a live session there is nothing to end, and no token to compare."""
        cookie = request.cookies.get(services.session_cookie)
        found = services.sessions.get(cookie, touch=False) if cookie else None
        logout_url: str | None = None
        if found is not None:
            session = signed_in(request)  # the CSRF token of the session that is about to end
            services.sessions.delete(session.id)  # first: whatever the IdP does, this session is over
            try:
                logout_url = await oidc.end_session_url(session.id_token)
            except Exception as error:  # noqa: BLE001 - the session is over whatever the IdP lookup does
                log("end_session_url_failed", level="warn", request_id=getattr(request.state, "request_id", None), reason=type(error).__name__)
        response = JSONResponse({"logout_url": logout_url})
        clear(response, services.session_cookie, samesite="strict")
        return response

    # --- health -------------------------------------------------------------------------------------

    @app.get("/health/live", include_in_schema=False)
    async def health_live() -> dict[str, str]:
        return {"status": "live"}

    @app.get("/health/ready", include_in_schema=False)
    async def health_ready() -> JSONResponse:
        reasons = []
        if not await oidc.ensure_ready():
            reasons.append("idp_unavailable")
        if not await services.plane.reachable():
            reasons.append("control_plane_unreachable")
        if reasons:
            return JSONResponse({"status": "not_ready", "reasons": reasons}, status_code=503)
        return JSONResponse({"status": "ready"})

    # --- the allow-list -----------------------------------------------------------------------------

    async def forward(request: Request, path: str) -> Response:
        session = signed_in(request)
        try:
            response = await services.plane.handle(request, session, path, lambda ended: services.sessions.delete(ended.id))
        except Problem as problem:
            # An unreachable IdP is the console's trouble, not the user's activity: a tab that keeps
            # polling through an outage must not hold the session open past its idle limit.
            if not (problem.status == 503 and problem.code == "idp_unavailable"):
                mark_activity(request, session)
            raise
        mark_activity(request, session)
        return response

    # `path` goes to the forwarder exactly as the router captured it: the forwarder compares it with
    # the request's own path to catch what the router's pattern drops (a trailing newline).
    @app.api_route(MANAGED_PREFIX + "/{path:path}", methods=MANAGED_METHODS, include_in_schema=False)
    async def managed(request: Request, path: str) -> Response:
        return await forward(request, path)

    @app.api_route(MANAGED_PREFIX, methods=MANAGED_METHODS, include_in_schema=False)
    async def managed_root(request: Request) -> Response:
        return await forward(request, "")

    mount_static(app, settings.static_dir)
    return app
