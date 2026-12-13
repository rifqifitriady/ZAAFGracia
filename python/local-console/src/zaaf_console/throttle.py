"""Login lockout: 5 failed sign-ins lock that username for 30 seconds (in memory)."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

MAX_FAILURES = 5
LOCK_SECONDS = 30.0
MAX_TRACKED_USERNAMES = 1024


@dataclass
class _Entry:
    failures: int = 0
    locked_until: float = 0.0
    last_failure: float = 0.0


class LoginThrottle:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        self._lock = threading.Lock()  # FastAPI runs sync endpoints in a thread pool

    def retry_after(self, username: str) -> int | None:
        """Whole seconds until `username` may try again, or None when it is not locked."""
        key = _key(username)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.locked_until == 0.0:
                return None
            remaining = entry.locked_until - self._clock()
            if remaining <= 0:
                del self._entries[key]
                return None
            return math.ceil(remaining)

    def begin_attempt(self, username: str) -> int | None:
        """Atomically check the lock and, when free, reserve one attempt as a failure up front.

        Returns the whole seconds to wait when `username` is locked. Otherwise it counts the attempt as a
        failure right away (the 5th reservation locks immediately, so at most 5 slow verifications can be
        running per window however many requests arrive at once) and returns None. The caller must call
        `record_success` when the verification succeeds; a failure needs no second call.
        """
        key = _key(username)
        with self._lock:
            now = self._clock()
            entry = self._entries.get(key)
            if entry is not None and entry.locked_until != 0.0:
                remaining = entry.locked_until - now
                if remaining > 0:
                    return math.ceil(remaining)
                del self._entries[key]
            self._count_failure(key, now)
            return None

    def record_failure(self, username: str) -> None:
        with self._lock:
            self._count_failure(_key(username), self._clock())

    def _count_failure(self, key: str, now: float) -> None:
        """Counts one failure for `key`. The caller holds the lock."""
        if len(self._entries) >= MAX_TRACKED_USERNAMES:
            # Only entries that are neither locked nor recent may go. Dropping a recent partial
            # count would let an attacker reset a username's count by flooding other usernames.
            # Memory stays bounded by the rate of counted attempts: at most that many entries
            # can be younger than LOCK_SECONDS.
            self._entries = {k: e for k, e in self._entries.items() if not _is_stale(e, now)}
        entry = self._entries.get(key)
        if entry is None or _is_stale(entry, now):
            entry = self._entries[key] = _Entry()
        entry.failures += 1
        entry.last_failure = now
        if entry.failures >= MAX_FAILURES:
            entry.locked_until = now + LOCK_SECONDS

    def record_success(self, username: str) -> None:
        with self._lock:
            self._entries.pop(_key(username), None)


def _is_stale(entry: _Entry, now: float) -> bool:
    """True when the entry is not locked and its last failure is at least LOCK_SECONDS old."""
    return entry.locked_until <= now and now - entry.last_failure >= LOCK_SECONDS


def _key(username: str) -> str:
    return username.casefold()
