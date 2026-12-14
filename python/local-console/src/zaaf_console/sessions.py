"""Server-side sessions: random 256-bit ids, 8 h absolute and 30 min idle expiry (in memory)."""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

ABSOLUTE_LIFETIME_SECONDS = 8 * 60 * 60
IDLE_TIMEOUT_SECONDS = 30 * 60
REAUTH_WINDOW_SECONDS = 10 * 60


@dataclass
class Session:
    id: str
    username: str
    created_at: float
    last_seen: float
    # Last password check after sign-in (Apply / Rollback re-auth); sign-in itself counts as one.
    reauth_at: float | None = None


class SessionStore:
    # Wall clock on purpose: time.monotonic stops during laptop suspend, which would let sessions outlive 8 h / 30 min.
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()  # FastAPI runs sync dependencies in a thread pool

    def create(self, username: str) -> Session:
        now = self._clock()
        session = Session(secrets.token_urlsafe(32), username, now, now)
        with self._lock:
            # Sweep abandoned sessions, which are otherwise only purged when their own id is looked up.
            for stale_id in [sid for sid, s in self._sessions.items() if self._is_expired(s, now)]:
                del self._sessions[stale_id]
            self._sessions[session.id] = session
        return session

    @staticmethod
    def _is_expired(session: Session, now: float) -> bool:
        return (
            now - session.created_at >= ABSOLUTE_LIFETIME_SECONDS
            or now - session.last_seen >= IDLE_TIMEOUT_SECONDS
        )

    def get(self, session_id: str) -> Session | None:
        """Returns the live session and marks it as used, or None (expired sessions are removed)."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            now = self._clock()
            if self._is_expired(session, now):
                del self._sessions[session_id]
                return None
            session.last_seen = now
            return session

    def reauth_due(self, session: Session) -> bool:
        """True when Apply or Rollback must ask for the password again (10 min since the last check)."""
        with self._lock:
            last = max(session.created_at, session.reauth_at or 0.0)
        return self._clock() - last >= REAUTH_WINDOW_SECONDS

    def mark_reauth(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session.reauth_at = self._clock()

    def delete(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def delete_all(self) -> None:
        with self._lock:
            self._sessions.clear()
