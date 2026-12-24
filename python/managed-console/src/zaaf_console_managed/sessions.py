"""Server-side sessions and pending sign-ins, in memory (spec D3).

A session id is 256 random bits. The session holds the user's tokens, which never leave this
process. Wall clock on purpose: a monotonic clock stops during suspend and would let a session
outlive its 8 h and 30 min limits.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import unquote

from zaaf_console_managed.oidc import Identity, Tokens
from zaaf_console_managed.settings import SessionSettings

LOGIN_TTL_SECONDS = 600
MAX_PENDING_LOGINS = 1000
# At the session cap, the longest-idle session is evicted only when it has been idle this long.
EVICTABLE_IDLE_SECONDS = 300
RETURN_PATH_MAX = 512
# A step-up is never "from the future" by more than this: the wall clock may be nudged back a little, but a
# jump back must not keep an old step-up fresh (it fails closed).
STEP_UP_BACKWARD_SKEW_SECONDS = 5
SECRET_BYTES = 32  # 256 bits for session ids, CSRF tokens, `state`, `nonce` and the login binder
VERIFIER_BYTES = 48  # 64 characters, inside RFC 7636's 43 to 128


class TooManySessions(Exception):
    """The session cap is reached and nothing can be evicted (503 `too_many_sessions`)."""


@dataclass(eq=False)
class Session:
    # `id` and `csrf_token` are credentials too: repr() must not put them in a log line.
    id: str = field(repr=False)
    subject: str
    display: str
    csrf_token: str = field(repr=False)
    created_at: float
    last_seen: float
    # Sign-in time. See `stepped_up_at` for the clock that dangerous actions check.
    authenticated_at: float
    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    id_token: str | None = field(repr=False)
    access_expires_at: float = 0.0
    refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    in_flight: int = 0
    # The last sign-in or step-up. Dangerous actions need it to be within `step_up.window_seconds` (spec D5).
    # 0.0 means "never": a session built without it is stale for every window.
    stepped_up_at: float = 0.0

    def step_up_fresh(self, now: float, window: int) -> bool:
        """True while the last sign-in or step-up is at most `window` seconds old. An age below
        `-STEP_UP_BACKWARD_SKEW_SECONDS` (the clock jumped back) is not fresh."""
        return -STEP_UP_BACKWARD_SKEW_SECONDS <= now - self.stepped_up_at <= window

    def apply(self, tokens: Tokens) -> None:
        """Takes the tokens of a refresh. The ID token is not touched: the only one kept is the one
        verified at sign-in (a refresh response's `id_token` is not verified)."""
        self.access_token = tokens.access_token
        self.refresh_token = tokens.refresh_token
        self.access_expires_at = tokens.access_expires_at


class SessionStore:
    def __init__(self, settings: SessionSettings, clock: Callable[[], float] = time.time) -> None:
        self._settings = settings
        self._clock = clock
        self._sessions: dict[str, Session] = {}

    def _expired(self, session: Session, now: float) -> bool:
        return (
            now - session.created_at >= self._settings.absolute_seconds
            or now - session.last_seen >= self._settings.idle_seconds
        )

    def create(self, identity: Identity, tokens: Tokens, *, stepped_up: bool = True) -> Session:
        """A new session with a new id (never a previous one: no fixation). `stepped_up` says whether the sign-in
        counts as a step-up; when it does not, the first dangerous action asks for one."""
        now = self._clock()
        for stale in [sid for sid, s in self._sessions.items() if self._expired(s, now)]:
            del self._sessions[stale]
        if len(self._sessions) >= self._settings.max_sessions:
            oldest = min(self._sessions.values(), key=lambda s: s.last_seen)
            if now - oldest.last_seen < EVICTABLE_IDLE_SECONDS:
                raise TooManySessions()
            del self._sessions[oldest.id]
        session = Session(
            id=secrets.token_urlsafe(SECRET_BYTES), subject=identity.subject, display=identity.display,
            csrf_token=secrets.token_urlsafe(SECRET_BYTES), created_at=now, last_seen=now, authenticated_at=now,
            stepped_up_at=now if stepped_up else 0.0,
            access_token=tokens.access_token, refresh_token=tokens.refresh_token, id_token=tokens.id_token,
            access_expires_at=tokens.access_expires_at,
        )
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str, *, touch: bool = True) -> Session | None:
        """The live session, marked as used unless `touch` is False (the caller then decides, with
        `touch()`, whether the request counted as activity); an expired one is removed and None returned."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        now = self._clock()
        if self._expired(session, now):
            del self._sessions[session_id]
            return None
        if touch:
            session.last_seen = now
        return session

    def touch(self, session: Session) -> None:
        """Marks the session as used now (it restarts the idle timer, never the absolute one)."""
        session.last_seen = self._clock()

    def delete(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def __len__(self) -> int:
        return len(self._sessions)


_MAX_DECODE_ROUNDS = 4
_REFUSED_PREFIXES = ("/api", "/auth")  # the endpoints, not pages of the SPA
_QUERY_OR_FRAGMENT = re.compile(r"[?#]")


def _return_layer_ok(layer: str) -> bool:
    """One spelling of the path (as sent, or percent-decoded) must itself be a same-origin SPA path."""
    if not layer.startswith("/") or layer.startswith("//") or "\\" in layer:
        return False
    # Controls, format characters (bidirectional overrides, zero-width), line and paragraph separators.
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in layer):
        return False
    path = _QUERY_OR_FRAGMENT.split(layer, maxsplit=1)[0]
    if any(segment in (".", "..") for segment in path.split("/")):
        return False  # a browser would resolve these and could climb into /api or /auth
    lowered = path.lower()
    return not any(lowered == prefix or lowered.startswith(prefix + "/") for prefix in _REFUSED_PREFIXES)


def safe_return_path(value: object) -> str:
    """A same-origin absolute path with a single leading slash, else "/". The SPA's own routes only:
    API and auth paths are not a place to land.

    Stricter than the spec's list, on purpose (a refused value only costs the user the landing page):
    only printable ASCII is accepted as sent (browsers percent-encode everything else, so a genuine
    return path never has any; this also removes slash and backslash lookalikes), dot segments are
    refused, and the value is checked again after one, two and more rounds of percent-decoding, so
    that `/%2fevil.example.com` or `/%255cevil.example.com` cannot become `//evil.example.com` in a
    client or proxy that decodes it."""
    if not isinstance(value, str) or len(value) > RETURN_PATH_MAX:
        return "/"
    if not all("!" <= c <= "~" for c in value):
        return "/"
    layer = value
    for _ in range(_MAX_DECODE_ROUNDS + 1):
        if not _return_layer_ok(layer):
            return "/"
        decoded = unquote(layer)
        if decoded == layer:
            return value
        layer = decoded
    return "/"  # still changing after several rounds of decoding: no genuine path is encoded that deep


@dataclass(frozen=True)
class LoginState:
    # Every field but `return_path` and `created_at` is a secret of this sign-in: keep it out of repr().
    state: str = field(repr=False)
    nonce: str = field(repr=False)
    verifier: str = field(repr=False)
    binder: str = field(repr=False)  # the value of the login cookie that ties this state to one browser
    return_path: str
    created_at: float
    # Set only for a step-up: the id of the session it renews. The Strict session cookie is not sent on the redirect
    # back from the IdP, so the callback finds the session through this field. A credential: never in repr().
    step_up_session: str | None = field(default=None, repr=False)


class LoginStore:
    """Pending sign-ins: single use, 10 minute TTL, at most 1000 (the oldest are dropped)."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._pending: dict[str, LoginState] = {}

    def create(self, return_path: str | None, step_up_session: str | None = None) -> LoginState:
        now = self._clock()
        for stale in [k for k, v in self._pending.items() if now - v.created_at >= LOGIN_TTL_SECONDS]:
            del self._pending[stale]
        while len(self._pending) >= MAX_PENDING_LOGINS:
            del self._pending[next(iter(self._pending))]
        login = LoginState(
            state=secrets.token_urlsafe(SECRET_BYTES), nonce=secrets.token_urlsafe(SECRET_BYTES),
            verifier=secrets.token_urlsafe(VERIFIER_BYTES), binder=secrets.token_urlsafe(SECRET_BYTES),
            return_path=safe_return_path(return_path), created_at=now, step_up_session=step_up_session,
        )
        self._pending[login.state] = login
        return login

    def take(self, state: str) -> LoginState | None:
        """Removes and returns the pending sign-in, or None when unknown, used or expired."""
        login = self._pending.pop(state, None)
        if login is None or self._clock() - login.created_at >= LOGIN_TTL_SECONDS:
            return None
        return login

    def __len__(self) -> int:
        return len(self._pending)
