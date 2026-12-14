"""What the gateway is running, compared with the live file and what the console last applied.

Cached for 2 s and fetched by one caller at a time, so browser polling never floods the admin socket
(gatewayd allows 8 connections). The file reads run in a worker thread, never on the event loop.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from starlette.concurrency import run_in_threadpool

from zaaf_console.admin_client import AdminClient, AdminError
from zaaf_console.apply_file import Applied, ApplyFileError, LiveFile, read_applied, sha256_hex

CACHE_SECONDS = 2.0
# gatewayd `GET /v1/status` (apps/gatewayd/src/admin.rs `status`); nothing else is relayed.
STATUS_FIELDS = (
    "version", "generation", "config_sha256", "activated_at_ms", "ready", "shutting_down",
    "listeners", "retained_generations", "last_reload", "capabilities",
)
_UNREADABLE = object()  # applied.json exists but cannot be trusted


class RuntimeView:
    def __init__(
        self,
        admin: AdminClient,
        live: LiveFile,
        state_dir: Path,
        *,
        clock: Callable[[], float] = time.monotonic,
        applied: Callable[[], Applied | None] | None = None,
        busy: Callable[[], bool] = lambda: False,
        settle: Callable[[], Awaitable[bool]] | None = None,
        on_status: Callable[[str | None, str | None], Awaitable[None]] | None = None,
    ) -> None:
        """`applied` reads the applied state (default: applied.json; the app passes `Applier.applied_state`, which
        includes a state the applier could not save yet). `busy` is true while an operation runs or an
        interrupted one waits for its reconcile: the live file is then ahead of the applied state by design, so
        drift is not reported (Task 5 review I2, U3a final review I2). `settle` retries a deferred reconcile
        before each snapshot (the app passes `Applier.retry_reconcile`; True when it ran, contract §8).
        `on_status(sha, reason)` hears each fresh answer: the `config_sha256` gatewayd reported (None when it
        did not report one), or the reason it could not be asked (the app's running-config holder, U3c I4)."""
        self._admin = admin
        self._live = live
        self._state_dir = state_dir
        self._applied = applied or (lambda: read_applied(state_dir))
        self._busy = busy
        self._settle = settle
        self._on_status = on_status
        self._clock = clock
        self._lock = asyncio.Lock()
        self._cached: dict[str, Any] | None = None
        self._cached_at = 0.0
        self._last_activation: tuple[Any, Any] | None = None  # (generation, activated_at_ms)

    def invalidate(self) -> None:
        self._cached = None

    async def snapshot(self) -> dict[str, Any]:
        if self._settle is not None and await self._settle():
            self.invalidate()  # the reconcile may have closed the operation and moved applied.json
        async with self._lock:
            if self._cached is not None and self._clock() - self._cached_at < CACHE_SECONDS:
                return self._cached
            self._cached = await self._fetch()
            self._cached_at = self._clock()
            return self._cached

    def _read_files(self) -> tuple[str | None, Any]:
        try:
            live_sha: str | None = sha256_hex(self._live.read())
        except ApplyFileError:
            live_sha = None
        try:
            applied: Any = self._applied()
        except ApplyFileError:
            applied = _UNREADABLE
        return live_sha, applied

    async def _fetch(self) -> dict[str, Any]:
        busy = self._busy()
        live_sha, applied = await run_in_threadpool(self._read_files)
        base: dict[str, Any] = {
            "live_sha256": live_sha,
            "applied": None if not isinstance(applied, Applied) else {
                "seq": applied.seq, "sha256": applied.sha256, "status": applied.status,
                "applied_at_ms": applied.applied_at_ms, "history_id": applied.history_id,
            },
        }
        try:
            ready = await self._admin.ready()
            status = await self._admin.status()
        except AdminError as error:
            reason = "socket_permission_denied" if error.kind == "permission_denied" else "gateway_unreachable"
            if self._on_status is not None:
                await self._on_status(None, reason)
            return {**base, "reachable": False, "reason": reason, "ready": False, "reasons": [], "status": None,
                    "flags": _flags(applied, live_sha, None, busy or self._busy()), "restarted": False}
        body = {k: status.body.get(k) for k in STATUS_FIELDS} if status.status == 200 else dict.fromkeys(STATUS_FIELDS)
        reasons = ready.body.get("reasons")
        active_sha = body["config_sha256"] if isinstance(body["config_sha256"], str) else None
        if self._on_status is not None:
            await self._on_status(active_sha, None)
        return {
            **base, "reachable": True, "reason": None,
            "ready": ready.status == 200 and body["ready"] is True,
            "reasons": [r for r in reasons if isinstance(r, str)] if isinstance(reasons, list) else [],
            "status": body, "flags": _flags(applied, live_sha, active_sha, busy or self._busy()),
            "restarted": self._restarted(body),
        }

    def _restarted(self, body: dict[str, Any]) -> bool:
        """gatewayd restarted since the last look: generations are process-local, so a restart shows as a lower
        generation, or the same generation activated at another time (spec §3.2 `stale`)."""
        generation, activated = body.get("generation"), body.get("activated_at_ms")
        if type(generation) is not int:
            return False
        previous, self._last_activation = self._last_activation, (generation, activated)
        if previous is None or type(previous[0]) is not int:
            return False
        return generation < previous[0] or (generation == previous[0] and activated != previous[1])


def _flags(applied: Any, live_sha: str | None, active_sha: str | None, busy: bool = False) -> dict[str, bool]:
    flags = _file_flags(applied, live_sha, active_sha)
    if busy:
        # Between the live write and the outcome the file is ahead of applied.json and of the runtime by design:
        # that is the console's own write, not an outside change. The outcome re-evaluates it.
        flags.update(drift=False, file_ahead_of_runtime=False, in_sync=False)
    return {**flags, "apply_in_progress": busy}


def _file_flags(applied: Any, live_sha: str | None, active_sha: str | None) -> dict[str, bool]:
    if applied is _UNREADABLE:
        # What the console applied is not known, so the live file cannot be called the applied one.
        return {"drift": True, "file_ahead_of_runtime": active_sha is not None and live_sha is not None
                and active_sha != live_sha, "restart_pending": False, "inconsistent": False, "in_sync": False}
    expected = applied.sha256 if applied is not None else live_sha
    return {
        "drift": live_sha is None or live_sha != expected,
        "file_ahead_of_runtime": active_sha is not None and live_sha is not None and active_sha != live_sha,
        # Cleared as soon as the restarted gateway serves the written file (the next apply records it).
        "restart_pending": applied is not None and applied.status == "restart_pending" and active_sha != live_sha,
        "inconsistent": applied is not None and applied.status == "inconsistent",
        "in_sync": active_sha is not None and live_sha == active_sha and live_sha == expected,
    }


def apply_capability(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """`{enabled, reason}` for /context, /runtime and the Apply button. Draft-side reasons are the browser's."""
    if snapshot is None:
        return {"enabled": False, "reason": "not_configured"}
    flags = snapshot["flags"]
    if not snapshot["reachable"]:
        return {"enabled": False, "reason": snapshot["reason"]}
    if not snapshot["ready"]:
        return {"enabled": False, "reason": "gateway_not_ready"}
    if flags.get("apply_in_progress"):
        return {"enabled": False, "reason": "apply_in_progress"}
    for flag in ("inconsistent", "restart_pending", "drift"):
        if flags[flag]:
            return {"enabled": False, "reason": "live_config_drift" if flag == "drift" else flag}
    if flags["file_ahead_of_runtime"]:
        return {"enabled": False, "reason": "live_file_mismatch"}
    return {"enabled": True, "reason": None}
