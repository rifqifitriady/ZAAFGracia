"""The allow-list forwarder (spec D6, §5.3).

The browser may reach only the routes in `ALLOW_LIST`. Path parameters and query parameters are
validated by type before use and the control-plane URL is rebuilt from the route's own template, so
a request cannot reach another control-plane path. The call carries the signed-in user's own access
token; the browser's `Cookie`, `Authorization` and `Host` are never forwarded, and only `ETag`,
`Retry-After` and `Content-Type` come back. Redirects are not followed.

The draft, validate, publish and set-creation rows come first, then the rollout operations (halt, promote, rollback, policy). The dangerous ones need a recent sign-in or step-up (`step_up_required` otherwise).

Everything runs on the event loop thread, so the in-flight counters and the session fields need no
lock; the only awaits that matter are the control-plane call and the token refresh.
"""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode
from uuid import UUID

import httpx2
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from zaaf_console_managed.logs import log
from zaaf_console_managed.oidc import IdpRejected, IdpUnavailable, OidcClient
from zaaf_console_managed.problems import Problem
from zaaf_console_managed.sessions import Session
from zaaf_console_managed.settings import Settings

API_PREFIX = "/api/v1"
READ_TIMEOUT_SECONDS = 10.0
WRITE_TIMEOUT_SECONDS = 20.0
REACHABLE_TIMEOUT_SECONDS = 3.0
# `/health/ready` is public: the control plane's answer is shared by everyone who asks within this long.
REACHABLE_CACHE_SECONDS = 3.0
# The whole request body must arrive within this long: it is read while one of the session's six slots
# is held, so a client that sends it one byte a minute must not keep the slot.
BODY_READ_SECONDS = 30.0
MAX_REQUEST_BYTES = 4_194_304
MAX_RESPONSE_BYTES = 8_388_608
PER_SESSION_LIMIT = 6
GLOBAL_LIMIT = 64
REFRESH_BEFORE_EXPIRY_SECONDS = 60.0
# After the IdP failed a refresh for a session, it is not asked again for this long (so a burst of
# requests does not queue behind one slow IdP timeout each).
IDP_RETRY_SECONDS = 5.0
BIGINT_MAX = 2**63 - 1
LIMIT_MAX = 200
RETRY_AFTER_SECONDS = "1"
NODE_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
DECIMAL_RE = re.compile(r"[1-9][0-9]{0,18}")
RETRY_AFTER_RE = re.compile(r"[0-9]{1,7}")
ETAG_RE = re.compile(r'(W/)?"[\x21\x23-\x7e]{0,128}"')
IF_MATCH_MAX = 64
JSON_TYPES = ("application/json", "application/problem+json")
SESSION_ENDING_CODES = frozenset({"authentication_required", "invalid_token"})
BODY_METHODS = frozenset({"POST", "PUT"})
ROUTE_METHODS = frozenset({"GET", "POST", "PUT", "DELETE"})

_BAD_RESPONSE = ("control_plane_bad_response", "The control plane sent an answer the console cannot use.")
_SESSION_ENDED = "Your session ended. Sign in again."


@dataclass(frozen=True)
class QueryParam:
    name: str
    kind: str  # "int" (1 to 2^63-1), "limit" (1 to `maximum`), "uuid", "node" (a node id), "text" (clean, at most `max_len`)
    max_len: int = 0
    maximum: int = LIMIT_MAX  # the largest `limit` the control plane route accepts


# Path placeholders: name -> kind. `{set}` and `{rollout}` are UUIDs, `{generation}` a positive integer.
PATH_KINDS = {"set": "uuid", "rollout": "uuid", "generation": "int"}
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


@dataclass(frozen=True)
class Route:
    method: str
    path: str  # under /api/managed; `{set}` and `{rollout}` are UUIDs, `{generation}` a positive integer
    target: str  # under /api/v1, with the same placeholders
    query: tuple[QueryParam, ...] = ()
    timeout: float = READ_TIMEOUT_SECONDS
    # Called with the whole request body before anything is sent; raises Problem to refuse, and returns True when this
    # body needs a step-up (publish with `rollout.mode = "immediate"`).
    body_guard: Callable[[bytes], bool] | None = None
    # The request always needs a step-up (rollback, promote, policy): spec D5.
    step_up: bool = False

    def __post_init__(self) -> None:
        names = _PLACEHOLDER.findall(self.path)
        ok = (
            self.method in ROUTE_METHODS
            and self.path.startswith("/")
            and self.target.startswith("/")
            and not self.path.endswith("/")
            and all(name in PATH_KINDS for name in names)
            and names == _PLACEHOLDER.findall(self.target)
            # a placeholder is a whole segment, never a part of one
            and all(not ("{" in part or "}" in part) or _PLACEHOLDER.fullmatch(part) for part in self.path[1:].split("/"))
        )
        if not ok:
            raise ValueError(f"malformed route {self.method} {self.path}")


def _json_once(body: bytes) -> Any:
    """The one JSON document in `body`. A repeated key is refused, because the console and the control plane could pick
    different values for it."""
    repeated: list[str] = []

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            repeated.append("key")
        return dict(items)

    try:
        document = json.loads(body.decode("utf-8"), parse_constant=_no_constant, object_pairs_hook=pairs)
    except (ValueError, RecursionError):
        raise Problem(400, "request_invalid", "The request is not valid.") from None
    if repeated:
        raise Problem(400, "request_invalid", "The request is not valid.")
    return document


def publish_body_guard(body: bytes) -> bool:
    """The publish body is the reviewed draft version and, optionally, `rollout: {mode}` (spec §5.3). Anything else never
    reaches the control plane. Returns True for `mode = "immediate"`, which needs a step-up (D5)."""
    document = _json_once(body)
    version = document.get("draft_version") if isinstance(document, dict) else None
    ok = isinstance(document, dict) and set(document) <= {"draft_version", "rollout"} and type(version) is int and 0 <= version <= BIGINT_MAX
    if not ok:
        raise Problem(422, "request_invalid", "The request is not valid.")
    if "rollout" not in document:
        return False
    rollout = document["rollout"]
    if not (isinstance(rollout, dict) and set(rollout) == {"mode"} and rollout["mode"] in ("canary", "immediate")):
        raise Problem(422, "request_invalid", "The request is not valid.")
    return rollout["mode"] == "immediate"


def empty_object_guard(body: bytes) -> bool:
    """Halt and promote carry no data (the control plane ignores the body): `{}` and nothing else."""
    document = _json_once(body)
    if not (isinstance(document, dict) and not document):
        raise Problem(422, "request_invalid", "The request is not valid.")
    return False


def _no_constant(_: str) -> None:
    raise ValueError  # NaN and Infinity are not JSON


PAGING = (QueryParam("before", "int"), QueryParam("limit", "limit"))
SET = "/sets/{set}"
CP_SET = "/deployment-sets/{set}"

# Reads first, then creating a set, the draft, validate and publish, then the rollout operations: rollback, halt, promote and the policy.
ALLOW_LIST: tuple[Route, ...] = (
    Route("GET", "/me", "/me"),
    Route("GET", "/sets", "/deployment-sets"),
    Route("GET", SET, CP_SET),
    Route("GET", SET + "/revisions", CP_SET + "/revisions", PAGING),
    Route("GET", SET + "/revisions/{generation}", CP_SET + "/revisions/{generation}"),
    Route("GET", SET + "/rollouts", CP_SET + "/rollouts", PAGING),
    Route("GET", SET + "/rollouts/{rollout}", CP_SET + "/rollouts/{rollout}"),
    Route("GET", SET + "/policy", CP_SET + "/policy"),
    # The node list takes up to 500 per page (nodes.py PAGE_MAX), the other lists 200.
    Route("GET", SET + "/nodes", CP_SET + "/nodes", (QueryParam("after", "node"), QueryParam("limit", "limit", maximum=500))),
    Route(
        "GET", "/audit", "/audit",
        (QueryParam("set_id", "uuid"), QueryParam("action", "text", 64), QueryParam("actor", "text", 255),
         QueryParam("result", "text", 16), QueryParam("before", "int"), QueryParam("limit", "limit")),
    ),
    Route("POST", "/sets", "/deployment-sets", timeout=WRITE_TIMEOUT_SECONDS),
    Route("GET", SET + "/draft", CP_SET + "/draft"),
    Route("PUT", SET + "/draft", CP_SET + "/draft", timeout=WRITE_TIMEOUT_SECONDS),
    Route("POST", SET + "/draft/validate", CP_SET + "/draft/validate", timeout=WRITE_TIMEOUT_SECONDS),
    Route("POST", SET + "/publish", CP_SET + "/publish", timeout=WRITE_TIMEOUT_SECONDS, body_guard=publish_body_guard),
    Route("POST", SET + "/rollback", CP_SET + "/rollback", timeout=WRITE_TIMEOUT_SECONDS, step_up=True),
    Route("POST", SET + "/rollouts/{rollout}/halt", CP_SET + "/rollouts/{rollout}/halt", timeout=WRITE_TIMEOUT_SECONDS, body_guard=empty_object_guard),
    Route("POST", SET + "/rollouts/{rollout}/promote", CP_SET + "/rollouts/{rollout}/promote", timeout=WRITE_TIMEOUT_SECONDS, body_guard=empty_object_guard, step_up=True),
    Route("PUT", SET + "/policy", CP_SET + "/policy", timeout=WRITE_TIMEOUT_SECONDS, step_up=True),
)


def _canonical_uuid(value: str) -> str | None:
    try:
        parsed = UUID(value)
    except ValueError:
        return None
    return str(parsed) if str(parsed) == value else None


def _positive_int(value: str, maximum: int) -> str | None:
    return value if DECIMAL_RE.fullmatch(value) and int(value) <= maximum else None


def _path_value(name: str, value: str) -> str | None:
    return _positive_int(value, BIGINT_MAX) if PATH_KINDS[name] == "int" else _canonical_uuid(value)


def _query_value(param: QueryParam, value: str) -> str | None:
    if param.kind == "int":
        return _positive_int(value, BIGINT_MAX)
    if param.kind == "limit":
        return _positive_int(value, param.maximum)
    if param.kind == "uuid":
        return _canonical_uuid(value)
    if param.kind == "node":
        return value if NODE_ID_RE.fullmatch(value) else None
    clean = 0 < len(value) <= param.max_len and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
    return value if clean else None


def match(routes: Sequence[Route], method: str, path: str) -> tuple[Route, dict[str, str]] | None:
    """The route and its validated path parameters, or None (404): unknown path (a trailing slash
    included), wrong method or a malformed id (which names no resource). `path` starts with "/"."""
    segments = path[1:].split("/") if path.startswith("/") else []
    for route in routes:
        pattern = route.path[1:].split("/")
        if route.method != method or len(pattern) != len(segments):
            continue
        params: dict[str, str] = {}
        for expected, actual in zip(pattern, segments, strict=True):
            if expected.startswith("{"):
                value = _path_value(expected[1:-1], actual)
                if value is None:
                    break
                params[expected[1:-1]] = value
            elif expected != actual:
                break
        else:
            return route, params
    return None


def rebuild_query(route: Route, request: Request) -> str:
    """The permitted query parameters only, validated, in the route's own order; an unknown, repeated
    or malformed one is 400. The browser's spelling is never forwarded: the string is built here."""
    allowed = {param.name: param for param in route.query}
    found: dict[str, str] = {}
    for name, value in request.query_params.multi_items():
        param = allowed.get(name)
        checked = _query_value(param, value) if param is not None else None
        if param is None or checked is None or name in found:
            raise Problem(400, "request_invalid", "The request is not valid.")
        found[name] = checked
    return urlencode([(param.name, found[param.name]) for param in route.query if param.name in found])


def _refused_json(content: bytes) -> bool:
    """True when `content` is not one JSON document that a browser's `JSON.parse` would accept."""
    def reject(_: str) -> None:
        raise ValueError  # NaN, Infinity: Python parses them, JSON does not have them

    try:
        json.loads(content.decode("utf-8"), parse_constant=reject)  # strict UTF-8: a BOM or UTF-16 text is refused
    except (ValueError, RecursionError):
        return True
    return False


class ControlPlane:
    def __init__(
        self,
        settings: Settings,
        oidc: OidcClient,
        *,
        routes: Sequence[Route] = ALLOW_LIST,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._base = settings.control_plane_url
        self._oidc = oidc
        self._routes = routes
        self._clock = clock
        self._step_up = settings.step_up
        verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(settings.control_plane_ca)) if settings.control_plane_ca else True
        )
        self._http = httpx2.AsyncClient(
            verify=verify, follow_redirects=False, trust_env=False, transport=transport,
            timeout=httpx2.Timeout(WRITE_TIMEOUT_SECONDS), limits=httpx2.Limits(max_connections=GLOBAL_LIMIT),
        )
        self._in_flight = 0
        self._probe: asyncio.Future[bool] | None = None
        self._reached = False
        self._reached_at: float | None = None
        self._idp_down_until: weakref.WeakKeyDictionary[Session, float] = weakref.WeakKeyDictionary()

    async def close(self) -> None:
        await self._http.aclose()

    async def reachable(self) -> bool:
        """True when the control plane answers its own `/health/live`. Never raises; not counted against
        the in-flight limits. The readiness URL is public, so the answer (either way) is kept for 3 s and
        callers that arrive while a probe runs share it: a flood of probes costs one call, not a pool."""
        now = self._clock()
        if self._reached_at is not None and 0 <= now - self._reached_at < REACHABLE_CACHE_SECONDS:
            return self._reached
        if self._probe is None:
            self._probe = asyncio.ensure_future(self._probe_once())
        return await asyncio.shield(self._probe)  # a waiter that is cancelled leaves the probe to the others

    async def _probe_once(self) -> bool:
        try:
            async with asyncio.timeout(REACHABLE_TIMEOUT_SECONDS):
                async with self._http.stream("GET", self._base + "/health/live", headers={"Accept": "application/json"}) as response:
                    reached = response.status_code == 200
        except Exception:  # noqa: BLE001 - refused, TLS failure, timeout, reset: all "not reachable"
            reached = False
        finally:
            self._probe = None
        self._reached, self._reached_at = reached, self._clock()
        return reached

    # --- the one entry point -----------------------------------------------------------------------

    async def handle(self, request: Request, session: Session, path: str, on_session_end: Callable[[Session], None]) -> Response:
        # Starlette's `{path:path}` pattern ends in `$`, which also matches before a final newline and
        # leaves the newline out of `path`: the path as received must end with exactly what is matched.
        if not request.scope["path"].endswith("/" + path):
            raise Problem(404, "not_found", "Not found.")
        found = match(self._routes, request.method, "/" + path)
        if found is None:
            raise Problem(404, "not_found", "Not found.")
        route, params = found
        target = API_PREFIX + route.target.format(**{k: quote(v, safe="") for k, v in params.items()})
        query = rebuild_query(route, request)
        if "set" in params:
            request.state.set_id = params["set"]
        headers = {"Accept": "application/json"}
        if_match = request.headers.getlist("if-match")
        if if_match:
            value = ", ".join(if_match)
            if len(value) > IF_MATCH_MAX or not all(0x20 <= ord(c) <= 0x7E for c in value):
                raise Problem(400, "request_invalid", "The request is not valid.")
            headers["If-Match"] = value
        # Capacity first: a refused request must not make the server read up to 4 MiB of body.
        if self._in_flight >= GLOBAL_LIMIT or session.in_flight >= PER_SESSION_LIMIT:
            raise Problem(429, "console_busy", "The console is busy. Try again in a moment.", headers={"Retry-After": RETRY_AFTER_SECONDS})
        self._in_flight += 1
        session.in_flight += 1
        try:
            if route.step_up and route.body_guard is None:
                self._require_step_up(session)  # nothing in the body can change the answer: do not read up to 4 MiB first
            body = await self._read_body(request) if route.method in BODY_METHODS else None
            needs_step_up = route.step_up
            if body is not None:
                if route.body_guard is not None:
                    needs_step_up = route.body_guard(body) or needs_step_up
                headers["Content-Type"] = "application/json"
            if needs_step_up:
                self._require_step_up(session)  # after the body checks: a malformed body is its own problem, not a step-up refusal
            return await self._call(request, session, route, target, query, headers, body, on_session_end)
        finally:
            self._in_flight -= 1
            session.in_flight -= 1

    def _require_step_up(self, session: Session) -> None:
        """Spec D5: a dangerous request needs a sign-in or step-up within `step_up.window_seconds`. The refusal does not end the
        session; the browser sends the person to `/auth/step-up` and back."""
        if self._step_up.enabled and not session.step_up_fresh(self._clock(), self._step_up.window_seconds):
            raise Problem(403, "step_up_required", "Confirm your identity again to do this.")

    @staticmethod
    async def _read_body(request: Request) -> bytes:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise Problem(415, "request_invalid", "The request body must be application/json.")
        body = bytearray()
        try:
            async with asyncio.timeout(BODY_READ_SECONDS):
                async for chunk in request.stream():
                    body += chunk
                    if len(body) > MAX_REQUEST_BYTES:
                        raise Problem(413, "request_invalid", "The request body is larger than 4 MiB.")
        except TimeoutError:
            raise Problem(408, "request_invalid", "The request body did not arrive in time.") from None
        except ClientDisconnect:  # nobody is left to read the answer; end it as an ordinary refusal
            raise Problem(400, "request_invalid", "The request body was not completed.") from None
        return bytes(body)

    # --- tokens --------------------------------------------------------------------------------------

    def _end(self, session: Session, on_session_end: Callable[[Session], None]) -> Problem:
        on_session_end(session)
        return Problem(401, "session_expired", _SESSION_ENDED)

    async def _token(self, session: Session, on_session_end: Callable[[Session], None], *, refused: str | None = None) -> str:
        """The session's access token, refreshed first when it ends within 60 s (one refresh at a time).

        `refused` is the token the control plane just answered 401 for: a refresh is then needed even
        when the clock says the token is fine, unless another request already replaced it.

        The IdP refusing the refresh token ends the session. The IdP being unreachable does not: a token
        that is still valid keeps working (and the refresh is retried later), and one that is not
        valid is answered with 503 `idp_unavailable` while the session stays signed in."""

        def current() -> bool:
            return session.access_token != refused and self._clock() < session.access_expires_at - REFRESH_BEFORE_EXPIRY_SECONDS

        if current():
            return session.access_token
        async with session.refresh_lock:
            if current():  # another request refreshed while this one waited
                return session.access_token
            needed = refused is not None and session.access_token == refused or self._clock() >= session.access_expires_at
            if session.refresh_token is None:
                if needed:
                    raise self._end(session, on_session_end)
                return session.access_token
            if self._clock() < self._idp_down_until.get(session, 0.0):
                return self._idp_down(session, needed)
            try:
                session.apply(await self._oidc.refresh(session.refresh_token))
            except IdpRejected:
                raise self._end(session, on_session_end) from None
            except IdpUnavailable:
                self._idp_down_until[session] = self._clock() + IDP_RETRY_SECONDS
                return self._idp_down(session, needed)
        return session.access_token

    @staticmethod
    def _idp_down(session: Session, needed: bool) -> str:
        if not needed:
            return session.access_token
        raise Problem(503, "idp_unavailable", "The identity provider is not reachable. Try again in a moment.", headers={"Retry-After": "5"})

    # --- the call ------------------------------------------------------------------------------------

    async def _call(
        self, request: Request, session: Session, route: Route, target: str, query: str,
        headers: dict[str, str], body: bytes | None, on_session_end: Callable[[Session], None],
    ) -> Response:
        url = self._base + target + (f"?{query}" if query else "")
        token = await self._token(session, on_session_end)
        status, response_headers, content = await self._send(request, route, url, headers, body, token)
        if status == 401 and self._session_ending(content):
            if route.method == "GET":
                token = await self._token(session, on_session_end, refused=token)
                status, response_headers, content = await self._send(request, route, url, headers, body, token)
                ended = status == 401 and self._session_ending(content)
            else:
                await self._token(session, on_session_end, refused=token)  # a mutation is never retried
                ended = True
            if ended:
                raise self._end(session, on_session_end)
        # `response_headers` holds only what `_passable` let through, plus the content type.
        if status == 204:
            return Response(status_code=204, headers=response_headers)
        return Response(content, status_code=status, headers=response_headers)

    @staticmethod
    def _session_ending(content: bytes) -> bool:
        try:
            return json.loads(content).get("code") in SESSION_ENDING_CODES
        except (ValueError, AttributeError, RecursionError):
            return False

    @staticmethod
    def _passable(headers: dict[str, str]) -> dict[str, str]:
        """The response headers that may go to the browser, each re-checked: a value that is not what the
        header should hold is dropped rather than passed on."""
        etag, retry_after = headers.get("etag", ""), headers.get("retry-after", "")
        out = {}
        if ETAG_RE.fullmatch(etag):
            out["etag"] = etag
        if RETRY_AFTER_RE.fullmatch(retry_after):
            out["retry-after"] = retry_after
        return out

    async def _send(
        self, request: Request, route: Route, url: str, headers: dict[str, str], body: bytes | None, token: str
    ) -> tuple[int, dict[str, str], bytes]:
        try:
            # One deadline for the whole exchange: the httpx timeouts apply to each read, so a body
            # that drips would otherwise never end.
            async with asyncio.timeout(route.timeout):
                async with self._http.stream(
                    route.method, url, headers={**headers, "Authorization": f"Bearer {token}"}, content=body,
                    timeout=httpx2.Timeout(route.timeout),
                ) as response:
                    status = response.status_code
                    raw_headers = {name.lower(): value for name, value in response.headers.items()}
                    declared = raw_headers.get("content-length", "")
                    if declared.isascii() and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                        raise Problem(502, *_BAD_RESPONSE)
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content += chunk
                        if len(content) > MAX_RESPONSE_BYTES:
                            raise Problem(502, *_BAD_RESPONSE)
        except Problem:
            raise
        except (httpx2.TimeoutException, TimeoutError):
            raise Problem(504, "control_plane_timeout", "The control plane did not answer in time.") from None
        except Exception as error:  # noqa: BLE001 - connection refused, TLS failure, reset: all "not reachable"
            # The class name only (an operator can tell a TLS failure from a refusal); never the message, which may carry a URL.
            log("control_plane_error", level="warn", request_id=getattr(request.state, "request_id", None), reason=type(error).__name__)
            raise Problem(502, "control_plane_unreachable", "The control plane is not reachable.") from None
        request_id = raw_headers.get("x-request-id", "")
        if 0 < len(request_id) <= 64 and request_id.isascii() and request_id.isprintable():
            request.state.upstream_request_id = request_id
        response_headers = self._passable(raw_headers)
        if status == 204:
            if content:  # a 204 has no body: the answer is broken, whatever it says
                raise Problem(502, *_BAD_RESPONSE)
            return status, response_headers, b""
        media_type = raw_headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if not (200 <= status < 300 or 400 <= status < 600) or media_type not in JSON_TYPES or _refused_json(bytes(content)):
            raise Problem(502, *_BAD_RESPONSE)
        response_headers["content-type"] = media_type
        return status, response_headers, bytes(content)
