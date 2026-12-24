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
from urllib.parse import unquote_plus, urlencode

import httpx2
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from zaaf_console_managed.forward import ALLOW_LIST, ControlPlane, Route
from zaaf_console_managed.logs import log
from zaaf_console_managed.oidc import IdpRejected, IdpUnavailable, IdTokenInvalid, Identity, OidcClient, pkce_challenge
from zaaf_console_managed.problems import Problem, install_problem_handlers
from zaaf_console_managed.ratelimit import ClientRateLimit, client_key
from zaaf_console_managed.security import SAFE_METHODS, ConsoleSecurity
from zaaf_console_managed.sessions import LoginState, LoginStore, Session, SessionStore, TooManySessions, safe_return_path
from zaaf_console_managed.settings import Settings
from zaaf_console_managed.static import mount_static

LOGIN_URL = "/auth/login"
LOGIN_COOKIE_SECONDS = 600
# Every method the route layer takes: the allow-list answers 404 for the ones it does not list, so the
# framework's own 405 never describes what exists under /api/managed. OPTIONS never gets this far (the
# security middleware refuses it) and CONNECT is an absolute-form target, which it refuses too.
MANAGED_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "TRACE"]
MANAGED_PREFIX = "/api/managed"
POLL_HEADER = "x-zaaf-poll"  # `1` on the SPA's background polls: they do not count as activity
# The fixed codes of `/signin?error=` (the SPA has the copy; IdP text is never echoed).
SIGNIN_ERRORS = ("state_invalid", "idp_unavailable", "login_cancelled", "access_denied", "login_failed", "too_many_sessions")
STEP_UP_MAX_AGE_SECONDS = 60  # spec D5: the IdP's `auth_time` may be at most this old
STEP_UP_AUTH_TIME_SKEW_SECONDS = 30  # an IdP clock slightly ahead of this server's is not a failure
# The `?stepup=` values the SPA has copy for (the result of a step-up is a redirect back to the page the person was on).
STEP_UP_RESULTS = ("ok", "step_up_failed", "idp_unavailable", "login_cancelled", "access_denied")


def with_step_up_result(path: str, result: str) -> str:
    """`path` (already a safe return path) with `stepup=<result>` as the only `stepup` pair of its query, placed before
    any fragment. A `stepup` the return path already carried (even a percent-encoded name) is dropped, so the page
    never sees two results."""
    if result not in STEP_UP_RESULTS:
        raise ValueError("not a step-up result")
    base, hash_mark, fragment = path.partition("#")
    target, _, query = base.partition("?")
    kept = [pair for pair in query.split("&") if pair and unquote_plus(pair.partition("=")[0]) != "stepup"]
    return f"{target}?{'&'.join([*kept, f'stepup={result}'])}{hash_mark}{fragment}"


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

    def step_up_done(request: Request, return_path: str, result: str, reason: str) -> Response:
        """The end of a step-up: back to the page the person was on, with a fixed result code and no other data. The
        session is not touched, whatever the result."""
        subject = getattr(request.state, "subject", None)
        request_id = getattr(request.state, "request_id", None)
        if result == "ok":
            log("step_up", request_id=request_id, subject=subject, code=result)
        else:
            log("step_up_failed", level="warn", request_id=request_id, subject=subject, code=result, reason=reason)
        response = RedirectResponse(with_step_up_result(return_path, result), status_code=302)
        clear(response, services.login_cookie, samesite="lax")
        return response

    def recent_authentication(identity: Identity, started_at: float | None = None) -> bool:
        """Whether the person really authenticated just now (spec D5): the IdP's `auth_time` is at most
        STEP_UP_MAX_AGE_SECONDS old and at most STEP_UP_AUTH_TIME_SKEW_SECONDS ahead. No `auth_time` is not recent.
        With `started_at` (when the sign-in request began) it must also not be earlier than that, less the same skew:
        someone who authenticates for a request authenticates after it started, so an old single sign-on session
        that happens to be under a minute old does not count."""
        if identity.auth_time is None:
            return False
        if started_at is not None and identity.auth_time < started_at - STEP_UP_AUTH_TIME_SKEW_SECONDS:
            return False
        return -STEP_UP_AUTH_TIME_SKEW_SECONDS <= clock() - identity.auth_time <= STEP_UP_MAX_AGE_SECONDS

    def login_cookie_on(response: Response, binder: str) -> Response:
        response.set_cookie(
            services.login_cookie, binder, max_age=LOGIN_COOKIE_SECONDS, path="/", secure=settings.secure,
            httponly=True, samesite="lax",
        )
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
        return login_cookie_on(RedirectResponse(url, status_code=302), pending.binder)

    @app.get("/auth/step-up", include_in_schema=False)
    async def step_up(request: Request) -> Response:
        if not settings.step_up.enabled:
            raise Problem(404, "not_found", "Not found.")
        return_path = request.query_params.get("return")
        cookie = request.cookies.get(services.session_cookie)
        session = services.sessions.get(cookie, touch=False) if cookie else None
        if session is None:  # nothing to renew: an ordinary sign-in that comes back to the same page
            return RedirectResponse(f"{LOGIN_URL}?{urlencode({'return': safe_return_path(return_path)})}", status_code=302)
        wait = services.login_limit.take(client_key(request.client.host if request.client else None))
        if wait > 0:
            raise Problem(429, "console_busy", "Too many sign-in attempts. Try again in a moment.",
                          headers={"Retry-After": str(math.ceil(wait))})
        request.state.subject = session.subject
        pending = services.logins.create(return_path, step_up_session=session.id)
        try:
            url = await oidc.authorization_url(
                state=pending.state, nonce=pending.nonce, challenge=pkce_challenge(pending.verifier), step_up=True
            )
        except IdpUnavailable:
            return step_up_done(request, pending.return_path, "idp_unavailable", "IdpUnavailable")
        return login_cookie_on(RedirectResponse(url, status_code=302), pending.binder)

    async def finish_step_up(request: Request, pending: LoginState, code: str) -> Response:
        session = services.sessions.get(pending.step_up_session or "", touch=False)
        if session is None:  # it ended while the person was at the IdP: there is nothing to renew
            return sign_in_failed(request, "state_invalid", "step_up_session_gone")
        request.state.subject = session.subject
        try:
            _, identity = await oidc.exchange_code(code, pending.verifier, pending.nonce)
        except IdpUnavailable:
            return step_up_done(request, pending.return_path, "idp_unavailable", "IdpUnavailable")
        except IdpRejected:
            return step_up_done(request, pending.return_path, "step_up_failed", "IdpRejected")
        except IdTokenInvalid as error:
            return step_up_done(request, pending.return_path, "step_up_failed", f"id_token_{error.reason}")
        # The session keeps its own tokens, id and CSRF token: the tokens of this exchange are dropped, so a step-up
        # can never change who the session belongs to or what it may call.
        session = services.sessions.get(pending.step_up_session or "", touch=False)  # it may have ended during the exchange
        if session is None:
            return sign_in_failed(request, "state_invalid", "step_up_session_gone")
        if identity.subject != session.subject:
            return step_up_done(request, pending.return_path, "step_up_failed", "subject_mismatch")
        if identity.auth_time is None:
            return step_up_done(request, pending.return_path, "step_up_failed", "auth_time_missing")
        if not recent_authentication(identity):
            return step_up_done(request, pending.return_path, "step_up_failed", "auth_time_out_of_range")
        session.stepped_up_at = clock()
        return step_up_done(request, pending.return_path, "ok", "ok")

    @app.get("/auth/callback", include_in_schema=False)
    async def callback(request: Request) -> Response:
        query = request.query_params
        binder = request.cookies.get(services.login_cookie)
        state = query.get("state", "")
        pending = services.logins.take(state) if state else None  # used up whatever happens next
        if "error" in query:
            denied = query["error"] == "access_denied"
            code = "access_denied" if denied else "login_cancelled"
            reason = "access_denied" if denied else "idp_error"
            if (pending is not None and pending.step_up_session is not None and binder is not None
                    and hmac.compare_digest(binder.encode(), pending.binder.encode())):
                return step_up_done(request, pending.return_path, code, reason)  # the session is still signed in
            return sign_in_failed(request, code, reason)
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
        if pending.step_up_session is not None:
            return await finish_step_up(request, pending, query["code"])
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
            # A sign-in counts as a step-up only when the person really authenticated just now: an IdP that reuses
            # its own single sign-on session reports an old `auth_time`, and then the first dangerous action asks.
            session = services.sessions.create(identity, tokens, stepped_up=recent_authentication(identity, pending.created_at))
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
            "step_up_until": _iso(
                session.stepped_up_at + settings.step_up.window_seconds if settings.step_up.enabled else absolute_end
            ),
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
