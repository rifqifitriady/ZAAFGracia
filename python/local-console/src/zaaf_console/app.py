"""FastAPI application factory: auth and console APIs plus the built web console on one origin.

Apply mode is on when `Settings.admin_socket` is set. Startup then, in this order:
1. takes the process-lifetime `flock` on STATE_DIR/apply.lock (a second console fails: `state_dir_in_use`);
2. creates the one History, AuditLog and Applier for the state dir;
3. reconciles a `started` audit record that a stopped console left open (before any request is served);
4. records the live file as revision 0 when there is no applied.json yet (later outside edits are drift);
5. uses the applied revision as the diff base; from then on the applier moves it (`on_applied`) whenever
   Apply, Rollback, Adopt or a reconcile makes other bytes the applied revision.

Live traffic reads `telemetry.metrics_address` from the configuration gatewayd runs, which is not
always the diff base: see `RunningConfig`.
The hourly history recorder starts with the app and scrapes every 60 s; see `history.py`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from fastapi import FastAPI
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from zaaf_console.admin_client import RELOAD_TIMEOUT, AdminClient
from zaaf_console.api_apply import router as apply_router
from zaaf_console.api_auth import router as auth_router
from zaaf_console.api_console import router as console_router
from zaaf_console.api_traffic import router as traffic_router
from zaaf_console.applier import VERIFY_WINDOW, Applier, ApplyRefused, CheckResult, acquire_state_lock
from zaaf_console.apply_file import Applied, ApplyFileError, History, LiveFile, read_applied, sha256_hex, write_applied
from zaaf_console.audit import AuditLog
from zaaf_console.auth_store import AuthStore
from zaaf_console.drafts import DraftStore
from zaaf_console.files import ensure_private_dir, parse_json
from zaaf_console.gatewayd import GatewaydError, GatewaydRunner
from zaaf_console.history import FILE_NAME as HISTORY_FILE
from zaaf_console.history import HistoryRecorder, HistoryStore
from zaaf_console.problems import Problem, install_problem_handlers
from zaaf_console.runtime import RuntimeView
from zaaf_console.security import install_local_security
from zaaf_console.sessions import SessionStore
from zaaf_console.throttle import LoginThrottle
from zaaf_console.traffic import TrafficCollector, TrafficUnavailable

# Shutdown waits this long for an operation whose client went away (reload timeout plus the verify window).
SHUTDOWN_SETTLE_SECONDS = RELOAD_TIMEOUT + VERIFY_WINDOW + 5.0

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    config_path: Path
    base: dict[str, Any]
    gatewayd: Path
    state_dir: Path
    port: int
    static_dir: Path | None
    # Apply mode: the socket of the gatewayd that serves `config_path`. None keeps the read-only behaviour.
    admin_socket: Path | None = None


class BaseHolder:
    """The diff base: the --config file, or the applied revision, which Apply, Rollback and Adopt move."""

    def __init__(self, document: dict[str, Any]) -> None:
        self._document = document

    def get(self) -> dict[str, Any]:
        return self._document

    def set(self, document: dict[str, Any]) -> None:
        self._document = document


class RunningConfig:
    """The configuration gatewayd runs: the one live traffic reads `telemetry.metrics_address` from.

    Read-only mode: the --config document, which is what gatewayd serves. Apply mode: the document whose sha256 is the
    `config_sha256` of gatewayd's last `/v1/status` answer, found among the live file and the kept revisions.
    Not the diff base (`BaseHolder`): after an acknowledged restart-pending Apply that holds a metrics address
    gatewayd only listens on after its restart. `metrics_address` is restart-required, so the address only
    changes when gatewayd restarts, and the status answer after the restart names the new document.

    When gatewayd cannot be asked, or runs bytes the console does not have, `get` raises `TrafficUnavailable`
    with that reason: the console never guesses which address to read.
    """

    def __init__(self, document: dict[str, Any] | None = None) -> None:
        self._document = document
        self._sha: str | None = None
        self._reason = "running_config_unknown"
        self.resolve: Callable[[str], dict[str, Any] | None] | None = None  # set in apply mode

    def get(self) -> dict[str, Any]:
        if self._document is None:
            raise TrafficUnavailable(self._reason)
        return self._document

    async def observe(self, sha: str | None, unreachable: str | None) -> None:
        """A fresh `/v1/status` result: the running sha, or why gatewayd could not be asked."""
        if unreachable is not None or sha is None:
            self._document, self._sha = None, None
            self._reason = "gateway_unreachable" if unreachable is not None else "running_config_unknown"
            return
        if sha == self._sha and self._document is not None:
            return
        document = None
        if self.resolve is not None:
            try:
                document = await run_in_threadpool(self.resolve, sha)
            except Exception:  # noqa: BLE001 - an unreadable revision is not proof of anything: unknown
                _log.warning("The configuration gatewayd runs could not be read.", exc_info=True)
        self._document, self._sha, self._reason = document, sha, "running_config_unknown"


def _running_resolver(live: LiveFile, history: History) -> Callable[[str], dict[str, Any] | None]:
    """Finds the document whose bytes hash to `sha`: the live file, else a kept revision; None when neither."""

    def resolve(sha: str) -> dict[str, Any] | None:
        loads: list[Callable[[], bytes]] = [live.read]
        try:
            loads += [lambda e=entry: history.load(e.history_id) for entry in history.list() if entry.sha256 == sha]
        except ApplyFileError:
            pass
        for load in loads:
            try:
                data = load()
            except ApplyFileError:
                continue
            if sha256_hex(data) != sha:
                continue
            try:
                document = parse_json(data)
            except ValueError:
                continue
            if isinstance(document, dict):
                return document
        return None

    return resolve


@dataclass(frozen=True)
class ApplyServices:
    live: LiveFile
    admin: AdminClient
    history: History
    audit: AuditLog
    applier: Applier
    runtime: RuntimeView


@dataclass(frozen=True)
class Services:
    settings: Settings
    auth: AuthStore
    sessions: SessionStore
    throttle: LoginThrottle
    drafts: DraftStore
    gatewayd: GatewaydRunner
    base: BaseHolder
    apply: ApplyServices | None
    traffic: TrafficCollector
    history: HistoryRecorder


def _metrics_address(document: dict[str, Any]) -> str | None:
    """Never raises: the console also holds configs gatewayd would refuse (`{"spec": []}` is a valid base)."""
    spec = document.get("spec")
    telemetry = spec.get("telemetry") if isinstance(spec, dict) else None
    address = telemetry.get("metrics_address") if isinstance(telemetry, dict) else None
    return address if isinstance(address, str) else None


def _checker(gatewayd: GatewaydRunner) -> Callable[[bytes], Any]:
    """`gatewayd check` on the exact bytes that will be written."""

    async def check(data: bytes) -> CheckResult:
        try:
            result = await gatewayd.check_bytes(data)
        except GatewaydError as error:
            if error.kind == "timeout":
                raise ApplyRefused(504, "gatewayd_timeout", "The validator did not answer in time.") from None
            code = "gatewayd_output_too_large" if error.kind == "output_too_large" else "gatewayd_failed"
            raise ApplyRefused(502, code, "The validator could not be run.") from None
        if result.exit_code == 0:
            return CheckResult(True, [])
        if result.exit_code == 1:
            errors = result.payload.get("errors", [])
            return CheckResult(False, errors if isinstance(errors, list) else [])
        raise ApplyRefused(502, "gatewayd_failed", "The validator could not be run.")

    return check


def _reconcile_now(applier: Applier) -> None:
    """Startup reconcile before any request is served. Inside a running loop (an embedding caller) the
    lifespan hook and the first apply-route call do it instead."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(applier.reconcile())


def _record_baseline(state_dir: Path, live: LiveFile, history: History) -> None:
    """First start in apply mode: the live file as it is now is revision 0. Any later outside edit is drift."""
    if read_applied(state_dir) is not None:
        return
    data = live.read()
    now = int(time.time() * 1000)
    write_applied(state_dir, Applied(0, sha256_hex(data), history.save(data, now), None, now, "ok"))


def _applied_base(settings: Settings, live: LiveFile, history: History) -> dict[str, Any]:
    """The applied revision's document: from history, else the live file when it still holds those bytes."""
    applied = read_applied(settings.state_dir)
    assert applied is not None  # _record_baseline ran
    candidates: list[Callable[[], bytes]] = [live.read]
    if applied.history_id is not None:
        candidates.insert(0, lambda: history.load(applied.history_id))
    for load in candidates:
        try:
            data = load()
        except ApplyFileError:
            continue
        if sha256_hex(data) != applied.sha256:
            continue
        try:
            document = parse_json(data)
        except ValueError:
            continue
        if isinstance(document, dict):
            return document
    # Neither holds the applied bytes (pruned history and an edited live file): drift shows it, Adopt fixes it.
    _log.warning("The applied revision is not available; the --config file is used as the diff base.")
    return settings.base


def _base_mover(holder: BaseHolder) -> Callable[[bytes], None]:
    """The applier's `on_applied`: the bytes that became the applied revision are the new diff base."""

    def on_applied(data: bytes) -> None:
        document = parse_json(data)
        if isinstance(document, dict):
            holder.set(document)

    return on_applied


def _apply_services(
    settings: Settings, runner: GatewaydRunner, admin: AdminClient | None, lock_fd: int, holder: BaseHolder,
    running: RunningConfig,
) -> tuple[ApplyServices, dict[str, Any]]:
    """Takes ownership of `lock_fd`: it is closed here on failure, by the Applier afterwards."""
    assert settings.admin_socket is not None
    try:
        live = LiveFile(settings.config_path.resolve())
        client = admin or AdminClient(settings.admin_socket)
        history = History(settings.state_dir)
        audit = AuditLog(settings.state_dir)  # the one AuditLog for this state dir (audit.py)
        applier = Applier(state_dir=settings.state_dir, live=live, admin=client, check=_checker(runner),
                          audit=audit, history=history, lock_fd=lock_fd, on_applied=_base_mover(holder))
    except BaseException:
        os.close(lock_fd)
        raise
    try:
        _reconcile_now(applier)
        _record_baseline(settings.state_dir, live, history)
        base = _applied_base(settings, live, history)
    except BaseException:
        applier.close()
        raise
    # An interrupted operation waiting for its reconcile is in flight too (contract §7, §8): never drift.
    running.resolve = _running_resolver(live, history)
    runtime = RuntimeView(client, live, settings.state_dir, applied=applier.applied_state,
                          busy=lambda: applier.busy() or applier.unsettled(), settle=applier.retry_reconcile,
                          on_status=running.observe)
    return ApplyServices(live, client, history, audit, applier, runtime), base


def create_app(
    settings: Settings,
    *,
    hasher: PasswordHasher | None = None,
    clock: Callable[[], float] | None = None,
    gatewayd: GatewaydRunner | None = None,
    admin: AdminClient | None = None,
    traffic_fetch: Callable[[str, int], Awaitable[str]] | None = None,
    history_fetch: Callable[[str, int], Awaitable[str]] | None = None,
) -> FastAPI:
    ensure_private_dir(settings.state_dir)
    # Apply mode: the lock first, so a second console fails before it touches anything in the state dir.
    lock_fd = acquire_state_lock(settings.state_dir) if settings.admin_socket is not None else None
    apply: ApplyServices | None = None
    try:
        runner = gatewayd or GatewaydRunner(settings.gatewayd)
        base = settings.base
        holder = BaseHolder(base)  # Apply, Rollback, Adopt and reconcile move it through `on_applied`
        running = RunningConfig(settings.base)  # Read-only mode: gatewayd serves the --config file
        if lock_fd is not None:
            owned, lock_fd = lock_fd, None  # _apply_services owns it from here, then the applier
            running = RunningConfig()  # apply mode: known from gatewayd's status answers only
            apply, base = _apply_services(settings, runner, admin, owned, holder, running)
            holder.set(base)
        # One injected clock drives both stores in tests. By default sessions use the wall clock (they must keep
        # expiring while the machine sleeps) and the lockout uses the monotonic clock.
        sessions = SessionStore(clock) if clock else SessionStore()
        throttle = LoginThrottle(clock) if clock else LoginThrottle()
        services = Services(
            settings=settings,
            auth=AuthStore.open(settings.state_dir, hasher),
            sessions=sessions,
            throttle=throttle,
            drafts=DraftStore.open(settings.state_dir, base),
            gatewayd=runner,
            base=holder,
            apply=apply,
            # The status answer that names the running configuration comes with each runtime snapshot
            # (cached 2 s), so a gatewayd restart is noticed even when only a traffic view is open.
            traffic=TrafficCollector(lambda: _metrics_address(running.get()),
                                     refresh=apply.runtime.snapshot if apply is not None else None,
                                     **({"fetch": traffic_fetch} if traffic_fetch else {})),
            history=HistoryRecorder(HistoryStore(settings.state_dir / HISTORY_FILE),
                                    lambda: _metrics_address(running.get()),
                                    refresh=apply.runtime.snapshot if apply is not None else None,
                                    **({"fetch": history_fetch} if history_fetch else {})),
        )
    except BaseException:
        if apply is not None:
            apply.applier.close()
        elif lock_fd is not None:
            os.close(lock_fd)
        raise

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if apply is not None:
            await apply.applier.reconcile()  # no-op when startup already reconciled
        services.history.start()
        yield
        await services.history.stop()
        await services.traffic.stop()  # the poller ends with the app, not by accident
        if apply is not None:
            # An operation whose client went away still runs: let it settle before the loop is torn down.
            await apply.applier.wait_idle(SHUTDOWN_SETTLE_SECONDS)

    app = FastAPI(title="ZAAF Gracia local console", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.services = services
    install_problem_handlers(app)
    install_local_security(app, settings.port)
    app.include_router(auth_router)
    app.include_router(console_router)
    app.include_router(apply_router)
    app.include_router(traffic_router)
    _mount_console(app, settings.static_dir)
    return app


def _mount_console(app: FastAPI, static_dir: Path | None) -> None:
    """Serves the built SPA. Unknown non-API paths get index.html; /api/* never falls back."""
    root = static_dir.resolve() if static_dir is not None else None

    @app.get("/{path:path}", include_in_schema=False)
    async def console(path: str) -> FileResponse:
        if path == "api" or path.startswith("api/"):
            raise Problem(404, "not_found", "Not Found")
        if root is None or not (root / "index.html").is_file():
            raise Problem(503, "console_not_built", "The web console is not built. Run `pnpm build` in apps/web-console.")
        try:
            candidate = (root / path).resolve()
            if path and candidate.is_relative_to(root) and candidate.is_file():
                if candidate == root / "index.html":  # the entry point must never be cached, same as the fallback
                    return FileResponse(candidate, headers={"Cache-Control": "no-store"})
                return FileResponse(candidate)
        except (OSError, ValueError):  # NUL byte or an over-long name: not a file, so the SPA answers
            pass
        return FileResponse(root / "index.html", headers={"Cache-Control": "no-store"})
