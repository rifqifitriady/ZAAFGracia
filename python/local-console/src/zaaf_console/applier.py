"""The apply / rollback / adopt pipeline: preconditions, write, reload, verify, revert (spec §3.3, §3.4).

One operation at a time (`asyncio.Lock` in the process, `flock(apply.lock)` across processes). Every
precondition failure raises `ApplyRefused` before the live file is touched. Once the file is written the
operation always ends in a terminal state returned as a result (never an exception): `active`,
`rejected`, `restart_pending`, `unverified`, `unknown` or `inconsistent`. Each state is only claimed when
it is known to be true:

- `active`: `/v1/status` shows the sha of the written bytes and the generation the reload answered.
- `rejected`: the runtime still serves the old bytes and the file was put back (`file_reverted`).
- `unverified`: the reload ran but status shows another sha or generation (another actor; no success claim).
- `unknown`: no answer settled it within the verify window; the file keeps the new bytes.
- `inconsistent`: the revert itself failed; further applies are refused until the file is restored
  (`restore_history_id` names the revision) and adopted.

The audit log gets a `started` record before the write and a `finished` record for every outcome; records
hold shas, codes, generations and pointers, never config bodies or messages.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from zaaf_console.admin_client import RELOAD_TIMEOUT, AdminClient, AdminError, AdminResponse
from zaaf_console.apply_file import (
    MAX_CONFIG_BYTES,
    Applied,
    ApplyFileError,
    History,
    LiveFile,
    read_applied,
    sha256_hex,
    write_applied,
)
from zaaf_console.audit import PROBLEMS_KEPT, REFUSED, AuditLog, audit_problems
from zaaf_console.files import parse_json
from zaaf_console.restart_check import restart_required

_log = logging.getLogger(__name__)

LOCK_FILE = "apply.lock"
RELOAD_RETRIES = 3
RETRY_DELAY = 2.0
VERIFY_WINDOW = 10.0
POLL_INTERVAL = 1.0
RESULTS_KEPT = 64
# A deferred reconcile is retried by `/runtime` and `/context` polls at most this often (contract §8).
RECONCILE_RETRY_SECONDS = 2.0
# A reload whose console stopped still runs to its end in gatewayd (it never watches the client); after this
# long since the `started` record it has either finished (and stamped `last_reload`) or never ran (Task 4 M3).
RELOAD_BOUND_MS = int(RELOAD_TIMEOUT * 1000)
AUDIT_PROBLEMS_KEPT = PROBLEMS_KEPT
# admin.rs: 409 `reload_in_progress` (another reload, or a timed-out prepare still running) and
# 503 `busy` (connection limit, answered without reading the request). Neither reloaded anything.
RETRYABLE = frozenset({"reload_in_progress", "busy"})
_SHA256 = re.compile(r"[0-9a-f]{64}")
# ApplyFileError codes raised before the write, as HTTP statuses (U3-api-contract §4; anything else is 500).
_FILE_ERROR_STATUS = {
    "live_config_drift": 409, "live_file_bind_mounted": 409, "live_dir_unavailable": 503, "config_too_large": 413,
}
# admin.rs reload problem codes that mean "the runtime published nothing and keeps the old snapshot".
_NOT_PUBLISHED = frozenset({"CONFIG_INVALID", "RESTART_REQUIRED", "not_ready", "shutting_down", "prepare_timeout"})

Kind = Literal["apply", "rollback"]


class ApplyRefused(Exception):
    """A precondition failed; the live file was not written. Becomes a Problem response."""

    def __init__(self, status: int, code: str, message: str, problems: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.problems = problems or []


@dataclass(frozen=True)
class CheckResult:
    valid: bool
    errors: list[dict[str, Any]]


@dataclass(frozen=True)
class Operation:
    operation_id: str
    kind: Kind
    user: str
    data: bytes
    draft_version: int | None = None
    history_id: str | None = None  # rollback: the revision being restored
    acknowledge_restart: bool = False
    # Rollback: the applied seq the user reviewed (If-Match), checked again under the lock.
    expected_seq: int | None = None


@dataclass
class _Run:
    """One operation past its preconditions."""

    op: Operation
    applied: Applied | None
    old: bytes
    old_sha: str
    new_sha: str
    generation_before: int
    previous_history: str | None = None
    new_history: str | None = None
    durable: bool | None = None  # None: nothing written yet; False once any write missed its directory fsync
    warnings: list[dict[str, Any]] = field(default_factory=list)
    finished: bool = False  # `_finish` ran (its writes are not repeated by the safety net)


def _is_int(value: object) -> bool:
    return type(value) is int


def _problems(errors: Any) -> list[dict[str, str]]:
    """gatewayd's `errors` / `warnings` (`Problem`: code, pointer, message), normalised."""
    if not isinstance(errors, list):
        return []
    return [
        {"code": str(e.get("code", "")), "pointer": str(e.get("pointer", "")), "message": str(e.get("message", ""))}
        for e in errors
        if isinstance(e, dict)
    ]


def _refused(error: ApplyFileError) -> ApplyRefused:
    return ApplyRefused(_FILE_ERROR_STATUS.get(error.code, 500), error.code, str(error))


def _warning(code: str, message: str) -> dict[str, str]:
    return {"code": code, "pointer": "", "message": message}


class Applier:
    def __init__(
        self,
        *,
        state_dir: Path,
        live: LiveFile,
        admin: AdminClient,
        check: Callable[[bytes], Awaitable[CheckResult]],
        audit: AuditLog,
        history: History,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        retry_delay: float = RETRY_DELAY,
        verify_window: float = VERIFY_WINDOW,
        poll_interval: float = POLL_INTERVAL,
        lock_fd: int | None = None,
        on_applied: Callable[[bytes], None] | None = None,
    ) -> None:
        """`on_applied(data)` is called with the bytes that became the applied revision (an `active` or
        `restart_pending` outcome, a reconcile that found the write live, an adopt), inside the operation, so the
        diff base moves even when the HTTP caller went away (U3a final review I2, m2)."""
        # First: a second console on the same state dir must fail before it touches anything. The app takes
        # the lock itself (`acquire_state_lock`) before it creates History, which removes stale temp files.
        self._lock_fd = lock_fd if lock_fd is not None else acquire_state_lock(state_dir)
        self._state_dir = state_dir
        self._live = live
        self._admin = admin
        self._check = check
        self._audit = audit  # the one AuditLog for this state dir (see audit.py)
        self._history = history
        self._clock = clock
        self._sleep = sleep
        self._retry_delay = retry_delay
        self._verify_window = verify_window
        self._poll_interval = poll_interval
        self._lock = asyncio.Lock()
        self._results: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._adopted: dict[str, bytes] = {}  # adopt replays return the adopted bytes too
        self._running: str | None = None
        self._claimed: set[str] = set()  # accepted by the API, not yet finished or refused (see `claim`)
        self._started_at = 0.0  # time.monotonic() when the running operation took the lock (duration_ms)
        self._reconciled = False
        # What applied.json should hold when saving it failed after a write (Task 4 review I1). It is the applied
        # state for this process, and every later operation tries to save it first.
        self._pending_applied: Applied | None = None
        self._tasks: set[asyncio.Task[Any]] = set()  # critical sections that outlive a cancelled caller (I2)
        self._unsettled: str | None = None  # a dangling operation reconcile could not settle yet (M3)
        self._unsettled_record: dict[str, Any] | None = None  # its `started` record (no log scan per retry)
        self._last_retry = -RECONCILE_RETRY_SECONDS  # time.monotonic() of the last poll-driven retry
        self._on_applied = on_applied

    def close(self) -> None:
        if self._lock_fd >= 0:
            os.close(self._lock_fd)
            self._lock_fd = -1

    def result(self, operation_id: str) -> dict[str, Any] | None:
        """The stored outcome of a finished operation (apply, rollback or adopt), else None.

        Refused operations are never stored. Use `in_flight` to tell "still running" from "unknown"."""
        return self._results.get(operation_id)

    def busy(self) -> bool:
        """True while an operation (or the reconcile) holds the lock: the live file may be ahead of applied.json."""
        return self._lock.locked()

    def unsettled(self) -> bool:
        """True while an interrupted operation waits for its reconcile: it is still in flight (contract §7, §8),
        so the runtime view reports `apply_in_progress`, never drift."""
        return self._unsettled is not None

    def applied_state(self) -> Applied | None:
        """The applied state: the one this process could not save yet, else applied.json (blocking read).

        Raises ApplyFileError (`applied_state_invalid`) when applied.json cannot be trusted."""
        pending = self._pending_applied
        return pending if pending is not None else read_applied(self._state_dir)

    def _current_applied(self) -> Applied | None:
        """`applied_state`, under the lock: a pending state is saved first when the state dir accepts it again."""
        pending = self._pending_applied
        if pending is None:
            return read_applied(self._state_dir)
        try:
            write_applied(self._state_dir, pending)
        except ApplyFileError:
            _log.warning("STATE_DIR/applied.json still cannot be saved; the applied state is kept in memory.")
            return pending
        self._pending_applied = None
        return pending

    def _save_applied(self, applied: Applied, warnings: list[dict[str, Any]]) -> None:
        """Saves the applied state after the live file was written. A failure keeps it in memory and warns."""
        try:
            write_applied(self._state_dir, applied)
        except Exception:  # noqa: BLE001 - the outcome already happened; never a raw exception from here
            _log.exception("STATE_DIR/applied.json could not be updated; the applied state is kept in memory.")
            self._pending_applied = applied
            warnings.append(_warning("applied_state_not_saved", "The applied state could not be saved."))
            return
        self._pending_applied = None

    def in_flight(self, operation_id: str) -> bool:
        """True while that operation is claimed or runs (U3-api-contract §2: 409 `apply_in_progress`, not 404)."""
        return self._running == operation_id or operation_id in self._claimed or self._unsettled == operation_id

    def claim(self, operation_id: str) -> bool:
        """Registers an operation the API accepted, before its slow steps (re-auth hashing, `gatewayd check`,
        reload), so a poll in that window is 409 and never 404 ("nothing written"). False when it is already
        in flight. The caller must `release` it when the request ends; a stored outcome outlives the claim."""
        if self.in_flight(operation_id):
            return False
        self._claimed.add(operation_id)
        return True

    def release(self, operation_id: str) -> None:
        self._claimed.discard(operation_id)

    def stored_outcome(self, operation_id: str) -> dict[str, Any] | None:
        """The stored outcome from memory, else rebuilt from the audit log (after a restart or eviction).

        Blocking (reads the audit log): call it from a worker thread. A result rebuilt from the audit log has
        what the record holds: problems keep code and pointer (message \"\"), warnings are empty, and an
        `inconsistent` result names no revision (`applied.json` does)."""
        if (stored := self._results.get(operation_id)) is not None:
            return stored
        record = self._audit.find_outcome(operation_id)
        return None if record is None else result_from_record(record)

    async def reconcile(self) -> None:
        """Startup reconcile (spec §3.3): close a `started` record a stopped console left, once."""
        if self._reconciled:
            return
        await self._lock.acquire()  # waits for a running operation; reconcile is never refused
        await self._shielded(None, self._reconcile_once)

    async def retry_reconcile(self) -> bool:
        """A poll's retry of a deferred reconcile (contract §8). Single flight: it never waits behind a running
        operation or another retry, and runs at most once per RECONCILE_RETRY_SECONDS. True when it ran."""
        if self._reconciled or self._lock.locked():
            return False
        now = time.monotonic()
        if now - self._last_retry < RECONCILE_RETRY_SECONDS:
            return False
        self._last_retry = now
        await self.reconcile()  # the lock is free and nobody waits: taken without suspending
        return True

    async def wait_idle(self, timeout: float) -> None:
        """Waits up to `timeout` seconds for running critical sections (app shutdown: let a reload settle)."""
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)

    async def _exclusive[T](self, operation_id: str, body: Callable[[], Awaitable[T]]) -> T:
        """Runs `body` under the lock as its own task (Task 4 review I2). A cancelled caller only stops waiting:
        the task finishes the pipeline, stores the outcome and releases the lock, so the audit pair always closes
        and `GET /apply/{id}` answers 409, then the stored outcome."""
        if self._lock.locked():
            raise ApplyRefused(409, "apply_in_progress", "Another apply or rollback is running.")
        await self._lock.acquire()  # free and nobody waiting (checked above): returns without suspending
        return await self._shielded(operation_id, body)

    async def _shielded[T](self, operation_id: str | None, body: Callable[[], Awaitable[T]]) -> T:
        """The lock is held. Starts `body` as a task that releases it, and waits for it behind a shield."""
        self._running, self._started_at = operation_id, time.monotonic()
        try:
            task = asyncio.get_running_loop().create_task(self._owning(body))
        except BaseException:
            self._running = None
            self._lock.release()
            raise
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return await asyncio.shield(task)

    async def _owning[T](self, body: Callable[[], Awaitable[T]]) -> T:
        try:
            return await body()
        except asyncio.CancelledError:
            # The task itself was cancelled (the loop is shutting down). A `started` record may be left open:
            # the next reconcile in this process (or at the next start) closes it from evidence.
            self._reconciled = False
            raise
        finally:
            self._running = None  # the outcome was stored first (no reader sees neither)
            self._lock.release()

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved: a caller that stopped waiting must not leave it "never retrieved"

    def _replay(self, operation_id: str, kind: str) -> dict[str, Any] | None:
        """The stored outcome of `operation_id`, if it was an operation of this kind; another kind is a conflict
        (Task 4 review M4: an adopt must never replay an apply, with empty bytes as the new base)."""
        stored = self._results.get(operation_id)
        if stored is not None and stored.get("kind") != kind:
            raise ApplyRefused(409, "operation_conflict", "This operation id was used for another kind of operation.")
        return stored

    def _store(self, operation_id: str, result: dict[str, Any]) -> None:
        self._results[operation_id] = result
        while len(self._results) > RESULTS_KEPT:
            evicted, _ = self._results.popitem(last=False)
            self._adopted.pop(evicted, None)

    def _now_ms(self) -> int:
        return int(self._clock() * 1000)

    def _duration_ms(self) -> int:
        return max(0, int((time.monotonic() - self._started_at) * 1000))

    # --- adopt ---------------------------------------------------------------------------------

    async def adopt_live(self, *, operation_id: str, user: str, expected_seq: int) -> tuple[dict[str, Any], bytes]:
        """"Adopt live file": the live bytes become the applied revision (after an outside edit or a failed revert).

        A stored outcome for `operation_id` is replayed (with the bytes that were adopted)."""
        if (stored := self._replay(operation_id, "adopt")) is not None:
            return stored, self._adopted.get(operation_id, b"")

        async def body() -> tuple[dict[str, Any], bytes]:
            result, data = await self._adopt_locked(operation_id, user, expected_seq)
            self._store(operation_id, result)
            self._adopted[operation_id] = data
            return result, data

        return await self._exclusive(operation_id, body)

    async def _adopt_locked(self, operation_id: str, user: str, expected_seq: int) -> tuple[dict[str, Any], bytes]:
        # Adopt is the operator saying "the live file is the truth": an operation reconcile could not settle yet
        # is closed as `unknown` first, so it can never be reverted over the adopted file later.
        await self._reconcile_once(force=True)
        try:
            applied = self._current_applied()
            seq = applied.seq if applied is not None else 0
            if expected_seq != seq:
                raise ApplyRefused(412, "version_conflict", "Another apply or rollback happened since you looked.")
            data = self._live.read()
            try:
                document = parse_json(data)
            except ValueError:
                document = None
            if not isinstance(document, dict):
                raise ApplyRefused(422, "live_file_invalid", "The live file is not a JSON configuration.")
            sha, now = sha256_hex(data), self._now_ms()
            history_id = self._history.save(data, now)
            write_applied(self._state_dir, Applied(seq + 1, sha, history_id, None, now, "ok"))
        except ApplyFileError as error:
            raise _refused(error) from None
        self._pending_applied = None  # the adopted state replaces anything this process could not save
        self._notify_applied(data)
        warnings: list[dict[str, Any]] = []
        audit_id = self._audit_finish(
            {"kind": "adopt_base", "phase": "single", "operation_id": operation_id, "user": user,
             "sha_before": applied.sha256 if applied is not None else None, "sha_after": sha,
             "http_status": 200, "duration_ms": self._duration_ms()},
            warnings,
        )
        result = {"operation_id": operation_id, "kind": "adopt", "sha256": sha, "audit_id": audit_id, "warnings": warnings}
        return result, data

    # --- apply / rollback ----------------------------------------------------------------------

    async def run(self, op: Operation) -> dict[str, Any]:
        if (stored := self._replay(op.operation_id, op.kind)) is not None:
            return stored

        async def body() -> dict[str, Any]:
            await self._reconcile_once()
            if self._unsettled is not None:
                raise ApplyRefused(409, "apply_in_progress", "An interrupted operation is still settling; try again.")
            result = await self._run_locked(op)
            self._store(op.operation_id, result)
            return result

        return await self._exclusive(op.operation_id, body)

    async def _run_locked(self, op: Operation) -> dict[str, Any]:
        run, restart = await self._preconditions(op)
        try:
            self._audit.append(self._record(run, "started"))
        except (OSError, ValueError):
            _log.exception("The audit log could not be written; nothing was applied.")
            raise ApplyRefused(500, "audit_unavailable", "The audit log could not be written.") from None
        try:
            now = self._now_ms()
            # History first: once the live file holds the new bytes, both revisions are already stored.
            # Prune never deletes the revision applied.json names, nor the previous one: an `inconsistent`
            # result tells the operator to restore it (Task 4 review I3).
            run.previous_history = self._history.save(run.old, now)
            if run.applied is None:
                run.applied = Applied(0, run.old_sha, run.previous_history, run.generation_before, now, "ok")
                write_applied(self._state_dir, run.applied)
            run.new_history = self._history.save(
                op.data, now, protect={run.previous_history, run.applied.history_id},
            )
            self._note_durability(run, self._live.replace(op.data, expected_sha256=run.old_sha))
        except ApplyFileError as error:
            # The live file still holds the old bytes: close the audit pair as a refusal (never a stored or
            # replayed outcome, contract §1), then refuse like a precondition.
            refused = _refused(error)
            self._close_refused(run, refused)
            raise refused from None
        # The live file holds the new bytes: from here every path ends in a result, never an exception.
        try:
            if restart:
                return self._finish(run, "restart_pending", problems=restart)
            return await self._reload(run)
        except Exception:  # noqa: BLE001 - a bug or an unexpected error must not hide a written file
            _log.exception("The operation failed unexpectedly after the live file was written.")
            if run.finished:
                return self._result(run, "unknown", code="internal")
            return self._finish(run, "unknown", code="internal")

    async def _preconditions(self, op: Operation) -> tuple[_Run, list[dict[str, str]]]:
        if len(op.data) > MAX_CONFIG_BYTES:
            raise ApplyRefused(413, "config_too_large", f"The configuration is larger than {MAX_CONFIG_BYTES} bytes.")
        try:
            applied = self._current_applied()
        except ApplyFileError as error:
            raise _refused(error) from None
        if op.expected_seq is not None and op.expected_seq != (applied.seq if applied is not None else 0):
            raise ApplyRefused(412, "version_conflict", "Another apply or rollback happened since you looked.")
        if applied is not None and applied.status == "inconsistent":
            revision = f"revision {applied.history_id}" if applied.history_id else "the last applied revision"
            raise ApplyRefused(
                409, "inconsistent", f"A previous revert failed. Restore {revision} to the live file, then adopt it.",
            )
        check = await self._check(op.data)
        if not check.valid:
            raise ApplyRefused(422, "CONFIG_INVALID", "The configuration is not valid.", check.errors)
        try:
            candidate = parse_json(op.data)
        except ValueError:
            candidate = None
        if not isinstance(candidate, dict):
            raise ApplyRefused(422, "CONFIG_INVALID", "The configuration is not a JSON object.")
        status = await self._probe()
        active_sha, generation_before = status["config_sha256"], status["generation"]
        try:
            live_bytes = self._live.read()
        except ApplyFileError as error:
            raise _refused(error) from None
        live_sha = sha256_hex(live_bytes)
        expected = applied.sha256 if applied is not None else live_sha
        if live_sha != expected:
            raise ApplyRefused(409, "live_config_drift", "The live file was changed outside the console.")
        if applied is not None and applied.status == "restart_pending":
            if active_sha != live_sha:
                raise ApplyRefused(409, "restart_pending", "Restart gatewayd to load the written file first.")
            # gatewayd was restarted and serves the written file: the pending flag clears.
            applied = Applied(applied.seq, applied.sha256, applied.history_id, generation_before, applied.applied_at_ms, "ok")
            try:
                write_applied(self._state_dir, applied)
            except ApplyFileError as error:
                raise _refused(error) from None
        if active_sha != live_sha:
            # Contract §8: the file is the applied one, but gatewayd runs other bytes (a reload that never ran,
            # or gatewayd started on another file). Adopt cannot fix it; a `gatewayd reload` or restart does.
            raise ApplyRefused(409, "live_file_mismatch", "The running gateway does not serve the live file.")
        try:
            base = parse_json(live_bytes)
        except ValueError:
            base = None
        if not isinstance(base, dict):
            raise ApplyRefused(409, "live_file_invalid", "The live file is not a JSON configuration.")
        restart = restart_required(base, candidate)
        if restart and not op.acknowledge_restart:
            raise ApplyRefused(409, "RESTART_REQUIRED", "These changes need a gateway restart.", restart)
        run = _Run(op, applied, live_bytes, live_sha, sha256_hex(op.data), generation_before)
        return run, restart

    async def _probe(self) -> dict[str, Any]:
        """Reachable, ready, not shutting down; returns the status body with a usable sha and generation."""
        try:
            ready = await self._admin.ready()
            status = await self._admin.status()
        except AdminError as error:
            code = "socket_permission_denied" if error.kind == "permission_denied" else "gateway_unreachable"
            raise ApplyRefused(503, code, str(error)) from None
        # admin.rs: /health/ready is 503 while starting or shutting down; status.ready is ready && !shutting_down.
        if ready.status != 200 or status.status != 200 or status.body.get("ready") is not True:
            raise ApplyRefused(503, "gateway_not_ready", "The gateway is not ready.")
        sha, generation = status.body.get("config_sha256"), status.body.get("generation")
        if not (isinstance(sha, str) and _SHA256.fullmatch(sha)) or not _is_int(generation) or generation < 0:
            raise ApplyRefused(503, "gateway_unreachable", "The gateway status answer is not usable.")
        return status.body

    async def _reload(self, run: _Run) -> dict[str, Any]:
        response: AdminResponse | None = None
        for attempt in range(RELOAD_RETRIES + 1):
            sent_at_ms = self._now_ms()  # gatewayd stamps `last_reload.at_ms` after it ran the request (M1)
            try:
                response = await self._admin.reload()
            except AdminError as error:
                if not error.sent:  # never reached gatewayd: the old snapshot is certainly still active
                    return self._revert(run, "socket_error", [])
                return await self._settle(run, answer=None, sent_at_ms=sent_at_ms)
            code = str(response.body.get("code", ""))
            if response.status == 200 or code not in RETRYABLE or attempt == RELOAD_RETRIES:
                break
            await self._sleep(self._retry_delay)
        assert response is not None
        if response.status != 200:
            code = str(response.body.get("code", "")) or "reload_failed"
            problems = _problems(response.body.get("errors"))
            if code in RETRYABLE:
                return await self._revert_unless_published(run, "busy", problems)
            if code in _NOT_PUBLISHED:
                # 422 CONFIG_INVALID, 409 RESTART_REQUIRED, 503 not_ready / shutting_down, 504 prepare_timeout:
                # this reload published nothing and the runtime keeps the old snapshot.
                return await self._revert_unless_published(run, code, problems)
            if response.status < 500:
                # Any other 4xx (404 / 405 from a gatewayd without this endpoint, 400): the reload never ran.
                return await self._revert_unless_published(run, "reload_not_applied", problems)
            # 500 `internal` (admin.rs answers it also for a panic after the new generation was published)
            # or an unexpected 5xx: look before reverting.
            return await self._after_internal(run, "internal", problems)
        try:
            status = await self._admin.status()
        except AdminError:
            return await self._settle(run, answer=response.body, sent_at_ms=None)
        return self._acknowledge(run, response.body, status.body)

    async def _revert_unless_published(self, run: _Run, code: str, problems: list[dict[str, str]]) -> dict[str, Any]:
        """This reload published nothing, but another one (a SIGHUP holding the reload lock) may have loaded the
        new file meanwhile (Task 4 review M2). Look once: the new sha running means never revert under it."""
        status = await self._status_or_none()
        if status is not None and run.new_sha != run.old_sha and status.get("config_sha256") == run.new_sha:
            generation = status.get("generation") if _is_int(status.get("generation")) else None
            return self._finish(run, "unverified", code=code, problems=problems, generation_after=generation)
        return self._revert(run, code, problems)

    @staticmethod
    def _ran_and_failed_since(status: dict[str, Any], sent_at_ms: int) -> bool:
        """`last_reload` shows a reload that finished (not `ok`) at or after the request was sent. admin.rs sets
        it in `finish`, before answering, for every outcome but `busy`; so the request is "not applied", not
        "not applied yet" (Task 4 review M1)."""
        last = status.get("last_reload")
        if not isinstance(last, dict):
            return False
        at_ms = last.get("at_ms")
        return _is_int(at_ms) and at_ms >= sent_at_ms and last.get("result") != "ok"

    def _acknowledge(self, run: _Run, answer: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
        """ACK: active only when status shows the written sha and the generation the reload answered."""
        generation = answer.get("generation")
        status_generation = status.get("generation") if _is_int(status.get("generation")) else None
        run.warnings.extend(_problems(answer.get("warnings")))
        if _is_int(generation) and status.get("config_sha256") == run.new_sha and status_generation == generation:
            return self._finish(run, "active", generation_after=generation, changed=answer.get("changed") is True)
        return self._finish(run, "unverified", generation_after=status_generation)

    async def _status_or_none(self) -> dict[str, Any] | None:
        try:
            return (await self._admin.status()).body
        except AdminError:
            return None

    async def _after_internal(self, run: _Run, code: str, problems: list[dict[str, str]]) -> dict[str, Any]:
        status = await self._status_or_none()
        sha = status.get("config_sha256") if status is not None else None
        if sha == run.old_sha:
            return self._revert(run, code, problems)
        generation = status.get("generation") if status is not None and _is_int(status.get("generation")) else None
        if sha == run.new_sha:  # published despite the error: never revert under a running generation
            return self._finish(run, "unverified", code=code, problems=problems, generation_after=generation)
        return self._finish(run, "unknown", code=code, problems=problems, generation_after=generation)

    async def _settle(self, run: _Run, *, answer: dict[str, Any] | None, sent_at_ms: int | None) -> dict[str, Any]:
        """The reload request left but the outcome is not known yet. Poll status; never revert blindly.

        `answer` is the reload's 200 body when it arrived (only the status call failed), else None. With no
        answer, the old sha is reverted only once `last_reload` shows this request ran and failed; until then
        the publish may still land, so polling goes on until the window ends (`unknown`)."""
        deadline = self._clock() + self._verify_window
        while True:
            status = await self._status_or_none()
            if status is not None and answer is not None:
                return self._acknowledge(run, answer, status)
            if status is not None:
                sha, generation = status.get("config_sha256"), status.get("generation")
                if sha == run.new_sha and _is_int(generation):
                    return self._finish(run, "active", generation_after=generation, changed=run.new_sha != run.old_sha)
                if (sha == run.old_sha and generation == run.generation_before and sent_at_ms is not None
                        and self._ran_and_failed_since(status, sent_at_ms)):
                    return self._revert(run, "reload_not_applied", [])
            if self._clock() >= deadline:
                generation = status.get("generation") if status is not None else None
                return self._finish(
                    run, "unknown", code="socket_error", generation_after=generation if _is_int(generation) else None,
                )
            await self._sleep(self._poll_interval)

    def _revert(self, run: _Run, code: str, problems: list[dict[str, str]]) -> dict[str, Any]:
        """The runtime kept the old snapshot: put the old bytes back by the same guarded write (no reload)."""
        try:
            self._note_durability(run, self._live.replace(run.old, expected_sha256=run.new_sha))
        except ApplyFileError:
            return self._finish(run, "inconsistent", code="revert_failed", problems=problems)
        return self._finish(run, "rejected", code=code, problems=problems, reverted=True)

    def _notify_applied(self, data: bytes) -> None:
        """Tells the app which bytes are the applied revision now. A failure there never changes the outcome."""
        if self._on_applied is None:
            return
        try:
            self._on_applied(data)
        except Exception:  # noqa: BLE001 - the outcome already happened
            _log.exception("The diff base could not be moved to the applied revision.")

    def _note_durability(self, run: _Run, durable: bool) -> None:
        if not durable and run.durable is not False:
            run.warnings.append(_warning(
                "live_write_not_durable",
                "The live file was replaced but its directory could not be synced; the change may not survive a power loss.",
            ))
        run.durable = durable if run.durable is None else run.durable and durable

    # --- recording -----------------------------------------------------------------------------

    def _record(self, run: _Run, phase: str) -> dict[str, Any]:
        op = run.op
        return {
            "kind": op.kind, "phase": phase, "operation_id": op.operation_id, "user": op.user,
            "draft_version": op.draft_version, "history_id": op.history_id,
            "sha_before": run.old_sha, "sha_after": run.new_sha, "generation_before": run.generation_before,
            "acknowledge_restart": op.acknowledge_restart,  # reconcile closes an interrupted one as restart_pending
        }

    def _close_refused(self, run: _Run, refused: ApplyRefused) -> None:
        """Closes the audit pair of an operation refused after `started` (nothing written): state `refused`,
        the real HTTP status. `find_outcome` skips it, so a retry runs again (Task 5 review I1, Task 4 M5)."""
        try:
            self._audit.append({
                **self._record(run, "finished"), "state": REFUSED, "code": refused.code, "generation_after": None,
                "file_reverted": False, "durable": run.durable, **audit_problems(refused.problems),
                "http_status": refused.status, "duration_ms": self._duration_ms(),
            })
        except Exception:  # noqa: BLE001 - the refusal is answered anyway
            _log.exception("The audit log could not be written.")

    def _audit_finish(self, record: dict[str, Any], warnings: list[dict[str, Any]]) -> int | None:
        """Appends a closing record. The outcome already happened, so a failure is a warning, not an error."""
        try:
            return self._audit.append(record)["seq"]
        except Exception:  # noqa: BLE001 - OSError, ValueError or anything else: never a raw exception
            _log.exception("The audit log could not be written.")
            warnings.append(_warning("audit_write_failed", "The outcome could not be written to the audit log."))
            return None

    def _finish(
        self, run: _Run, state: str, *, code: str | None = None, problems: list[dict[str, str]] | None = None,
        generation_after: int | None = None, reverted: bool = False, changed: bool | None = None,
    ) -> dict[str, Any]:
        run.finished = True
        problems = problems or []
        restore = run.previous_history if state == "inconsistent" else None
        applied = run.applied
        # applied.json is written before the outcome is reported; a failure keeps it in memory (I1).
        if applied is not None and state in ("active", "restart_pending"):
            self._save_applied(Applied(
                applied.seq + 1, run.new_sha, run.new_history, generation_after if state == "active" else None,
                self._now_ms(), "ok" if state == "active" else "restart_pending",
            ), run.warnings)
            self._notify_applied(run.op.data)
        elif applied is not None and state == "inconsistent":
            self._save_applied(Applied(
                applied.seq, applied.sha256, restore, applied.generation_seen, applied.applied_at_ms, "inconsistent",
            ), run.warnings)
        audit_id = self._audit_finish({
            **self._record(run, "finished"),
            "state": state, "code": code, "generation_after": generation_after, "file_reverted": reverted,
            "durable": run.durable, **audit_problems(problems),
            # Once the file is written the answer is 200 whatever the state (spec §3.2).
            "http_status": 200, "duration_ms": self._duration_ms(),
        }, run.warnings)
        return self._result(run, state, code=code, problems=problems, generation_after=generation_after,
                            reverted=reverted, changed=changed, audit_id=audit_id, restore=restore)

    @staticmethod
    def _result(
        run: _Run, state: str, *, code: str | None = None, problems: list[dict[str, str]] | None = None,
        generation_after: int | None = None, reverted: bool = False, changed: bool | None = None,
        audit_id: int | None = None, restore: str | None = None,
    ) -> dict[str, Any]:
        return {
            "operation_id": run.op.operation_id, "kind": run.op.kind, "state": state, "code": code,
            "draft_version": run.op.draft_version, "sha256": run.new_sha, "previous_sha256": run.old_sha,
            "generation": {"before": run.generation_before, "after": generation_after},
            "changed": changed, "warnings": run.warnings, "problems": problems or [],
            "file_reverted": reverted, "audit_id": audit_id, "restore_history_id": restore,
        }

    # --- restart reconciliation ----------------------------------------------------------------

    async def _reconcile_once(self, *, force: bool = False) -> None:
        """Closes a `started` record left by a console that stopped mid-operation (spec §3.3), as `interrupted`,
        from what the gateway and the live file show. When that cannot be told yet (status unreachable, or the
        interrupted reload may still publish) it is deferred: the operation stays in flight and the next call
        tries again. `force` (adopt) closes such a record as `unknown` instead."""
        if self._reconciled:
            return
        latest = self._unsettled_record  # a deferred one: this process holds the flock, nobody else closes it
        if latest is None:
            try:
                latest = _dangling_started(self._audit)
            except (ValueError, KeyError, TypeError, AttributeError, OSError):
                _log.exception("The audit log could not be read; a dangling operation was not reconciled.")
                self._reconciled = True
                return
        if latest is None:
            self._reconciled, self._unsettled = True, None
            return
        settled = await self._settle_interrupted(latest)
        if settled is None and not force:
            operation_id = latest.get("operation_id")
            self._unsettled = operation_id if isinstance(operation_id, str) else ""
            self._unsettled_record = latest
            return
        state, reverted, generation = settled or ("unknown", False, None)
        keys = ("kind", "operation_id", "user", "draft_version", "history_id", "sha_before", "sha_after", "generation_before")
        self._audit_finish({
            **{k: latest.get(k) for k in keys}, "phase": "finished", "state": state, "code": "interrupted",
            "generation_after": generation, "file_reverted": reverted, "durable": None, "problems": [],
            "problem_count": 0,
        }, [])
        self._reconciled, self._unsettled, self._unsettled_record = True, None, None

    async def _settle_interrupted(self, started: dict[str, Any]) -> tuple[str, bool, int | None] | None:
        """(state, file_reverted, generation_after) for an interrupted operation, or None when it cannot be told yet."""
        status = await self._status_or_none()
        if status is None:
            return None  # deferred: never a guessed outcome while the gateway does not answer
        active, generation = status.get("config_sha256"), status.get("generation")
        generation = generation if _is_int(generation) else None
        try:
            live: bytes | None = self._live.read()
        except ApplyFileError:
            live = None
        live_sha = sha256_hex(live) if live is not None else None
        before, after = started.get("sha_before"), started.get("sha_after")
        if live is not None and live_sha == after and active == after:
            self._record_interrupted(after, live, generation, "ok")
            return "active", False, generation
        if live_sha == before and active == before:
            return "rejected", False, None  # nothing was written, or it was already put back
        if live is None or live_sha != after or active != before or before == after:
            return "unknown", False, None
        # The live file holds the new bytes and the runtime the old ones.
        if started.get("acknowledge_restart") is True:
            self._record_interrupted(after, live, None, "restart_pending")
            return "restart_pending", False, None
        started_ms = started.get("ts_ms")
        ran_and_failed = _is_int(started_ms) and self._ran_and_failed_since(status, started_ms)
        too_late = _is_int(started_ms) and self._now_ms() - started_ms >= RELOAD_BOUND_MS
        if not (ran_and_failed or too_late):
            return None  # deferred: the interrupted reload may still publish the new bytes
        return self._revert_interrupted(before, after)

    def _record_interrupted(self, sha: str, live: bytes, generation: int | None, status: str) -> None:
        """applied.json for an interrupted write that is now known to be live (or written, restart pending)."""
        try:
            applied = self._current_applied()
            if applied is not None and (applied.sha256 != sha or applied.status != status):
                now = self._now_ms()
                seq = applied.seq if applied.sha256 == sha else applied.seq + 1
                self._save_applied(Applied(seq, sha, self._history.save(live, now), generation, now, status), [])
        except ApplyFileError:
            _log.exception("The applied state could not be brought up to date after an interrupted apply.")
        self._notify_applied(live)  # the write is live (or written, restart pending): the new diff base

    def _revert_interrupted(self, before: str, after: str) -> tuple[str, bool, int | None]:
        """The interrupted reload ran and failed, or can no longer run: put the old bytes back from history."""
        try:
            entry = next((e for e in self._history.list() if e.sha256 == before), None)
            old = self._history.load(entry.history_id) if entry is not None else None
        except ApplyFileError:
            entry, old = None, None
        if entry is None or old is None:
            return "unknown", False, None
        try:
            self._live.replace(old, expected_sha256=after)
        except ApplyFileError:
            try:
                applied = self._current_applied()
            except ApplyFileError:
                applied = None
            if applied is not None:
                self._save_applied(Applied(applied.seq, applied.sha256, entry.history_id, applied.generation_seen,
                                           applied.applied_at_ms, "inconsistent"), [])
            return "inconsistent", False, None
        return "rejected", True, None


def _dangling_started(audit: AuditLog) -> dict[str, Any] | None:
    """The newest apply/rollback `started` record that no `finished` record closed, else None.

    Other records (`reauth_failed`, `apply_refused`, `adopt_base`) can follow a dangling `started`, so the
    newest line is not enough. One operation runs at a time, so only the newest `started` can be open."""
    finished: set[Any] = set()
    for record in audit.records():
        if record.get("phase") == "finished":
            finished.add(record.get("operation_id"))
        elif record.get("phase") == "started" and record.get("kind") in ("apply", "rollback"):
            return None if record.get("operation_id") in finished else record
    return None


def result_from_record(record: dict[str, Any]) -> dict[str, Any]:
    """An outcome rebuilt from its audit record, in the shape `run` / `adopt_live` returned."""
    if record.get("kind") == "adopt_base":
        return {"operation_id": record.get("operation_id"), "kind": "adopt", "sha256": record.get("sha_after"),
                "audit_id": record.get("seq"), "warnings": []}
    state = record.get("state")
    problems = record.get("problems") if isinstance(record.get("problems"), list) else []
    return {
        "operation_id": record.get("operation_id"), "kind": record.get("kind"), "state": state,
        "code": record.get("code"), "draft_version": record.get("draft_version"),
        "sha256": record.get("sha_after"), "previous_sha256": record.get("sha_before"),
        "generation": {"before": record.get("generation_before"), "after": record.get("generation_after")},
        "changed": None, "warnings": [],
        "problems": [{"code": p.get("code", ""), "pointer": p.get("pointer", ""), "message": ""} for p in problems],
        "file_reverted": record.get("file_reverted") is True, "audit_id": record.get("seq"),
        "restore_history_id": None,
    }


def acquire_state_lock(state_dir: Path) -> int:
    """`flock` on STATE_DIR/apply.lock for the process lifetime: one console per state dir."""
    fd = os.open(state_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise ApplyFileError("state_dir_in_use", "Another zaaf-console is using this state directory.") from None
    return fd
