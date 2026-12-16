"""Browser-facing protections as one pure ASGI middleware (spec D4, §17.2): the request id and the
request log, Host and Origin checks, the CSRF header rules, `OPTIONS` refused (CORS is never enabled),
the security headers and the Content Security Policy.

The per-session CSRF token needs the session, so it is checked where the session is loaded
(`app.require_session`). Everything that needs no session is decided here.

Pure ASGI (not `BaseHTTPMiddleware`) so streamed responses stay streamed and an exception raised
anywhere in the app still leaves through this layer with the headers on it. The headers are written
on the way out, over whatever the app set, so no handler can weaken them.

Header rules the checks rely on: a header that must be unique (`Host`, `Origin`, `X-ZAAF-Console`)
is refused when it is repeated, because a repeated header is how proxies and parsers disagree.
`X-Forwarded-*` and `Forwarded` are never read. The request id is always generated here, never taken
from the request.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from zaaf_console_managed.logs import log
from zaaf_console_managed.problems import Problem, problem_response
from zaaf_console_managed.settings import Settings

CSRF_HEADER = "x-zaaf-console"
SAFE_METHODS = frozenset({"GET"})  # spec D4: every non-GET request is a mutation for the guards
MAX_BODY_BYTES = 4_194_304  # the control plane's own cap
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
NO_STORE_PREFIXES = ("/api/", "/auth/", "/health/")
HSTS = "max-age=31536000"

_BODY_TOO_LARGE = Problem(413, "request_invalid", "The request body is larger than 4 MiB.")


def is_unprotected_host(path: str) -> bool:
    """Health probes address the pod, not the public name, so only they skip the Host check."""
    return path.startswith("/health/")


class ConsoleSecurity:
    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self._host = settings.public_host.lower()
        self._default_port = ":443" if settings.secure else ":80"
        self._origin = settings.public_origin
        self._hsts = settings.secure

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":  # the console has no WebSocket endpoint
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state: dict[str, Any] = scope.setdefault("state", {})
        state["request_id"] = str(uuid.uuid4())
        started = time.monotonic()
        # `started`: a response start has gone out; `answered`: this layer wrote the response, so
        # whatever the app sends afterwards is dropped.
        exchange: dict[str, Any] = {"status": 500, "started": False, "answered": False}
        path: str = scope["path"]
        no_store_path = path.startswith(NO_STORE_PREFIXES)

        async def emit(message: Message) -> None:
            if message["type"] == "http.response.start":
                exchange["status"], exchange["started"] = message["status"], True
                headers = MutableHeaders(scope=message)
                headers["X-Console-Request-ID"] = state["request_id"]
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
                headers["Content-Security-Policy"] = CSP
                if self._hsts:
                    headers["Strict-Transport-Security"] = HSTS
                if no_store_path or message["status"] >= 400:
                    headers["Cache-Control"] = "no-store"
            await send(message)

        async def send_from_app(message: Message) -> None:
            if not exchange["answered"]:
                await emit(message)

        async def answer(problem: Problem) -> bool:
            if exchange["started"] or exchange["answered"]:
                return False
            exchange["answered"] = True  # before the first await: the app's own response loses the race
            await problem_response(state, problem)(scope, receive, emit)
            return True

        received = 0

        async def receive_capped() -> Message:
            nonlocal received
            if exchange["answered"]:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    # Answered here, not by raising into the app: a framework may turn any exception
                    # from the body read into a different error. The app sees a disconnect.
                    await answer(_BODY_TOO_LARGE)
                    return {"type": "http.disconnect"}
            return message

        try:
            refusal = self._refusal(scope, path)
            if refusal is not None:
                await answer(refusal)
            else:
                await self.app(scope, receive_capped, send_from_app)
        except Exception as error:
            if exchange["answered"]:
                # The app failed after this layer had already answered (the body was refused and the
                # app was shown a disconnect): that failure is the refusal's echo, not a new event.
                return
            log("unhandled_exception", level="error", request_id=state["request_id"], reason=type(error).__qualname__)
            # A Problem that reached this layer means the app has no handler for it: still answer it.
            await answer(error if isinstance(error, Problem) else Problem(500, "internal", "Internal server error."))
        finally:
            route = scope.get("route")
            log(
                "request",
                request_id=state["request_id"],
                upstream_request_id=state.get("upstream_request_id"),
                method=scope["method"],
                route=getattr(route, "path", None),
                status=exchange["status"],
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                subject=state.get("subject"),
                set_id=state.get("set_id"),
                code=state.get("problem_code"),
            )

    def _normal_host(self, host: str) -> str:
        """The public origin is stored without its default port, so a client that spells it out matches."""
        host = host.lower()
        return host[: -len(self._default_port)] if host.endswith(self._default_port) else host

    def _refusal(self, scope: Scope, path: str) -> Problem | None:
        headers = Headers(scope=scope)
        method: str = scope["method"]
        raw_path = scope.get("raw_path")
        if not path.startswith("/") or (raw_path is not None and not raw_path.startswith(b"/")):
            # An absolute-form target ("GET http://host/x") or "*": the Host header would no longer
            # be the whole story about where the request is addressed.
            return Problem(400, "request_invalid", "The request target is not valid.")
        hosts = headers.getlist("host")
        if not is_unprotected_host(path) and (len(hosts) != 1 or self._normal_host(hosts[0]) != self._host):
            return Problem(403, "forbidden_host", "This console does not answer on that host name.")
        if method == "OPTIONS":
            return Problem(405, "method_not_allowed", "Method not allowed.")
        origins = headers.getlist("origin")
        if len(origins) > 1 or (origins and origins[0] != self._origin):
            return Problem(403, "forbidden_origin", "Requests from other origins are not allowed.")
        if method not in SAFE_METHODS:
            if not origins:
                return Problem(403, "forbidden_origin", "Changes need the console's own Origin.")
            if _cross_site(headers.getlist("sec-fetch-site")):
                return Problem(403, "forbidden_origin", "Requests from other sites are not allowed.")
            if headers.getlist(CSRF_HEADER) != ["1"]:
                return Problem(403, "csrf_invalid", "Changes need the X-ZAAF-Console: 1 header.")
        lengths = headers.getlist("content-length")
        if len(lengths) > 1 or (lengths and not (lengths[0].isascii() and lengths[0].isdigit())):
            return Problem(400, "request_invalid", "The Content-Length header is not valid.")
        if lengths:
            # Compared as text: int() refuses a string of thousands of digits, and such a length is
            # over the cap anyway.
            digits = lengths[0].lstrip("0")
            if len(digits) > len(str(MAX_BODY_BYTES)) or (digits and int(digits) > MAX_BODY_BYTES):
                return _BODY_TOO_LARGE
        return None


def _cross_site(values: list[str]) -> bool:
    """`Sec-Fetch-Site: cross-site` in any spelling; a repeated header cannot come from a browser."""
    return len(values) > 1 or any(token.strip().lower() == "cross-site" for value in values for token in value.split(","))
